#include "ringbuf.hpp"

#include <algorithm>
#include <cstring>

uint32_t rb_crc32(const uint8_t *d, size_t n) {
    uint32_t c = 0xFFFFFFFFu;
    for (size_t i = 0; i < n; i++) {
        c ^= d[i];
        for (int k = 0; k < 8; k++) c = (c >> 1) ^ (0xEDB88320u & (0u - (c & 1u)));
    }
    return ~c;
}

static uint32_t align4(uint32_t v) { return (v + 3u) & ~3u; }

RingBuf::RingBuf(FlashIO *io) : io_(io) {}

// Visit each record header in sector s. Stops at the first erased header.
// erased_tail tells the callback (on the final call) whether the space after
// the last record is clean; off==0 on that final call.
void RingBuf::walk(uint32_t s, const std::function<bool(uint32_t, const Hdr &, bool)> &fn) {
    uint32_t off = 8;
    Hdr h;
    while (off + sizeof(Hdr) <= FlashIO::kSector) {
        if (!io_->read(base(s) + off, &h, sizeof h)) return;
        if (h.magic == 0xFFFFFFFFu) {
            // Is the rest of the sector erased? (torn write check)
            uint8_t buf[64];
            bool clean = true;
            for (uint32_t p = off; p < FlashIO::kSector && clean; p += sizeof buf) {
                size_t n = std::min<size_t>(sizeof buf, FlashIO::kSector - p);
                io_->read(base(s) + p, buf, n);
                for (size_t i = 0; i < n; i++) if (buf[i] != 0xFF) { clean = false; break; }
            }
            Hdr end{};
            end.len = (uint16_t)off;   // smuggle the end offset to the caller
            fn(0, end, clean);
            return;
        }
        if (h.magic != kRecMagic || h.len == 0 || off + sizeof(Hdr) + h.len > FlashIO::kSector) {
            Hdr end{};
            end.len = (uint16_t)off;
            fn(0, end, false);   // garbage: treat rest of sector as sealed
            return;
        }
        if (!fn(off, h, false)) return;
        off += align4(sizeof(Hdr) + h.len);
    }
    Hdr end{};
    end.len = (uint16_t)FlashIO::kSector;
    fn(0, end, true);
}

uint32_t RingBuf::count_pending_in(uint32_t s) {
    uint32_t n = 0;
    walk(s, [&](uint32_t off, const Hdr &h, bool) {
        if (off && h.state == 0xFF) n++;
        return true;
    });
    return n;
}

bool RingBuf::init() {
    nsec_ = io_->size() / FlashIO::kSector;
    if (nsec_ < 2) return false;
    sec_seq_.assign(nsec_, 0);
    for (uint32_t s = 0; s < nsec_; s++) {
        uint32_t hdr[2];
        if (!io_->read(base(s), hdr, sizeof hdr)) return false;
        if (hdr[0] == kSecMagic && hdr[1] != 0 && hdr[1] != 0xFFFFFFFFu) sec_seq_[s] = hdr[1];
        else if (hdr[0] != 0xFFFFFFFFu) io_->erase_sector(s);   // foreign/garbage: reclaim
    }
    // Head = highest sequence number.
    bool any = false;
    for (uint32_t s = 0; s < nsec_; s++) {
        if (sec_seq_[s] && (!any || sec_seq_[s] > max_seq_)) { max_seq_ = sec_seq_[s]; head_sec_ = s; any = true; }
    }
    if (!any) {
        head_sec_ = 0;
        tail_sec_ = 0;
        if (!open_sector(0)) return false;
        ready_ = true;
        return true;
    }
    // Head write offset.
    head_off_ = FlashIO::kSector;
    walk(head_sec_, [&](uint32_t off, const Hdr &h, bool clean) {
        if (off == 0) head_off_ = clean ? h.len : FlashIO::kSector;
        return true;
    });
    // Tail = oldest-sequence live sector. Live sectors are contiguous
    // physically ending at head; walk backwards while seq decreases by one.
    tail_sec_ = head_sec_;
    for (uint32_t i = 1; i < nsec_; i++) {
        uint32_t prev = (head_sec_ + nsec_ - i) % nsec_;
        if (sec_seq_[prev] && sec_seq_[prev] + i == max_seq_) tail_sec_ = prev;
        else break;
    }
    // Count pending + corrupt; skip fully-acked sectors at the tail.
    pending_ = 0;
    for (uint32_t s = tail_sec_;; s = (s + 1) % nsec_) {
        walk(s, [&](uint32_t off, const Hdr &h, bool) {
            if (!off) return true;
            if (h.state == 0xFF) {
                std::vector<uint8_t> p(h.len);
                io_->read(base(s) + off + sizeof(Hdr), p.data(), h.len);
                if (rb_crc32(p.data(), h.len) == h.crc) pending_++;
                else { corrupt_++; uint8_t z = 0; io_->write(base(s) + off + 6, &z, 1); }
            }
            return true;
        });
        if (s == head_sec_) break;
    }
    advance_tail();
    ready_ = true;
    return true;
}

bool RingBuf::open_sector(uint32_t s) {
    if (!io_->erase_sector(s)) return false;
    uint32_t hdr[2] = {kSecMagic, ++max_seq_};
    if (!io_->write(base(s), hdr, sizeof hdr)) return false;
    sec_seq_[s] = max_seq_;
    head_sec_ = s;
    head_off_ = 8;
    return true;
}

void RingBuf::advance_tail() {
    while (tail_sec_ != head_sec_ && count_pending_in(tail_sec_) == 0) tail_sec_ = (tail_sec_ + 1) % nsec_;
}

bool RingBuf::append(const uint8_t *data, size_t len) {
    if (!ready_ || len == 0 || len > kMaxPayload) return false;
    uint32_t need = align4(sizeof(Hdr) + len);
    if (head_off_ + need > FlashIO::kSector) {
        uint32_t next = (head_sec_ + 1) % nsec_;
        if (next == tail_sec_) {
            // Full: drop the oldest sector.
            uint32_t lost = count_pending_in(tail_sec_);
            dropped_ += lost;
            pending_ -= std::min(pending_, lost);
            tail_sec_ = (tail_sec_ + 1) % nsec_;
        }
        if (!open_sector(next)) return false;
    }
    uint32_t off = base(head_sec_) + head_off_;
    if (!io_->write(off + sizeof(Hdr), data, len)) { head_off_ = FlashIO::kSector; return false; }
    Hdr h{kRecMagic, (uint16_t)len, 0xFF, 0xFF, rb_crc32(data, len)};
    if (!io_->write(off, &h, sizeof h)) { head_off_ = FlashIO::kSector; return false; }
    head_off_ += need;
    pending_++;
    return true;
}

std::vector<RbItem> RingBuf::peek(size_t n, size_t max_bytes) {
    std::vector<RbItem> out;
    if (!ready_ || pending_ == 0) return out;
    size_t bytes = 0;
    for (uint32_t s = tail_sec_;; s = (s + 1) % nsec_) {
        bool stop = false;
        walk(s, [&](uint32_t off, const Hdr &h, bool) {
            if (!off || h.state != 0xFF) return true;
            if (out.size() >= n || (bytes + h.len > max_bytes && !out.empty())) { stop = true; return false; }
            RbItem it{s, base(s) + off, std::vector<uint8_t>(h.len)};
            io_->read(it.offset + sizeof(Hdr), it.payload.data(), h.len);
            if (rb_crc32(it.payload.data(), h.len) != h.crc) {
                corrupt_++;
                uint8_t z = 0;
                io_->write(it.offset + 6, &z, 1);
                if (pending_) pending_--;
                return true;
            }
            bytes += h.len;
            out.push_back(std::move(it));
            return true;
        });
        if (stop || s == head_sec_) break;
    }
    return out;
}

void RingBuf::ack(const RbItem &it) {
    uint8_t state;
    if (!io_->read(it.offset + 6, &state, 1) || state != 0xFF) return;
    uint8_t z = 0;
    if (io_->write(it.offset + 6, &z, 1) && pending_) pending_--;
    advance_tail();
}
