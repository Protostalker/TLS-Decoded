// Flash ring buffer for readings awaiting cloud acknowledgement.
//
// Log-structured over a raw data partition, no filesystem: records are
// appended sequentially, sector by sector, so every sector is erased once
// per full lap (natural wear leveling; at ~300 readings/day of ~1 KB a
// 896 KB partition laps about every 3 days, i.e. centuries of flash life).
//
//   sector:  [u32 'TLSS'][u32 sector_seq] [record] [record] ...
//   record:  [u32 'TLSR'][u16 len][u8 state][u8 0xFF][u32 crc32][payload][pad to 4]
//            state 0xFF = pending, 0x00 = acked (flipped in place, no erase)
//
// Crash safety: payload is written before the header, so a power cut
// mid-write leaves an erased header over dirty bytes. The boot scan sees
// that and seals the sector (next append starts a fresh sector). A record
// never spans sectors. When full, the oldest sector is erased (readings
// dropped, counted in dropped()).
#pragma once
#include <cstddef>
#include <cstdint>
#include <functional>
#include <vector>

class FlashIO {
public:
    virtual ~FlashIO() = default;
    virtual size_t size() const = 0;
    virtual bool read(uint32_t off, void *dst, size_t len) = 0;
    virtual bool write(uint32_t off, const void *src, size_t len) = 0;
    virtual bool erase_sector(uint32_t sector) = 0;
    static constexpr uint32_t kSector = 4096;
};

struct RbItem {
    uint32_t sector;
    uint32_t offset;       // of the record header within the partition
    std::vector<uint8_t> payload;
};

class RingBuf {
public:
    static constexpr size_t kMaxPayload = FlashIO::kSector - 8 - 12;

    explicit RingBuf(FlashIO *io);
    bool init();                                  // scan; call once
    bool append(const uint8_t *data, size_t len); // false if too big / flash error
    // Oldest pending records, up to n items / max_bytes of payload.
    std::vector<RbItem> peek(size_t n, size_t max_bytes);
    void ack(const RbItem &it);
    uint32_t pending() const { return pending_; }
    uint32_t dropped() const { return dropped_; }
    uint32_t corrupt() const { return corrupt_; }

private:
    struct Hdr { uint32_t magic; uint16_t len; uint8_t state; uint8_t pad; uint32_t crc; };
    static_assert(sizeof(Hdr) == 12, "record header must be 12 bytes");
    static constexpr uint32_t kSecMagic = 0x53534C54;   // "TLSS"
    static constexpr uint32_t kRecMagic = 0x52534C54;   // "TLSR"

    FlashIO *io_;
    uint32_t nsec_ = 0;
    uint32_t head_sec_ = 0, head_off_ = 0;   // next write position (offset within sector)
    uint32_t tail_sec_ = 0;                  // oldest sector that may hold pending data
    uint32_t max_seq_ = 0;
    uint32_t pending_ = 0, dropped_ = 0, corrupt_ = 0;
    std::vector<uint32_t> sec_seq_;          // 0 = erased / unused
    bool ready_ = false;

    uint32_t base(uint32_t s) const { return s * FlashIO::kSector; }
    bool open_sector(uint32_t s);
    uint32_t count_pending_in(uint32_t s);
    void advance_tail();
    void walk(uint32_t s, const std::function<bool(uint32_t off, const Hdr &, bool erased_tail)> &fn);
};

uint32_t rb_crc32(const uint8_t *d, size_t n);
