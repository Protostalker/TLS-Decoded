#include "store.hpp"

#include <mutex>
#include "esp_log.h"
#include "esp_partition.h"

static const char *TAG = "store";

class PartitionIO : public FlashIO {
public:
    explicit PartitionIO(const esp_partition_t *p) : p_(p) {}
    size_t size() const override { return p_->size; }
    bool read(uint32_t off, void *d, size_t n) override { return esp_partition_read(p_, off, d, n) == ESP_OK; }
    bool write(uint32_t off, const void *s, size_t n) override { return esp_partition_write(p_, off, s, n) == ESP_OK; }
    bool erase_sector(uint32_t s) override { return esp_partition_erase_range(p_, s * kSector, kSector) == ESP_OK; }
private:
    const esp_partition_t *p_;
};

static std::mutex s_mu;
static PartitionIO *s_io = nullptr;
static RingBuf *s_rb = nullptr;

bool store_init() {
    const esp_partition_t *p = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, (esp_partition_subtype_t)0x40, "rbuf");
    if (!p) { ESP_LOGE(TAG, "rbuf partition missing (flash the partition table)"); return false; }
    s_io = new PartitionIO(p);
    s_rb = new RingBuf(s_io);
    if (!s_rb->init()) { ESP_LOGE(TAG, "ring buffer init failed"); return false; }
    ESP_LOGI(TAG, "%u KB buffer, %u readings pending, %u corrupt skipped",
             (unsigned)(p->size / 1024), (unsigned)s_rb->pending(), (unsigned)s_rb->corrupt());
    return true;
}

bool store_append(const Reading &r) {
    if (!s_rb) return false;
    auto bytes = reading_encode(r, RingBuf::kMaxPayload);
    std::lock_guard<std::mutex> l(s_mu);
    return s_rb->append(bytes.data(), bytes.size());
}

std::vector<RbItem> store_peek(size_t n, size_t max_bytes) {
    if (!s_rb) return {};
    std::lock_guard<std::mutex> l(s_mu);
    return s_rb->peek(n, max_bytes);
}

void store_ack(const RbItem &it) {
    if (!s_rb) return;
    std::lock_guard<std::mutex> l(s_mu);
    s_rb->ack(it);
}

uint32_t store_pending() { return s_rb ? s_rb->pending() : 0; }
uint32_t store_dropped() { return s_rb ? s_rb->dropped() : 0; }
uint32_t store_corrupt() { return s_rb ? s_rb->corrupt() : 0; }
