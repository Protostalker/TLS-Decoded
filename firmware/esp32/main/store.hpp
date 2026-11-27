// Thread-safe reading store on the "rbuf" flash partition (ringbuf.hpp).
#pragma once
#include <vector>
#include "record.hpp"
#include "ringbuf.hpp"

bool store_init();
bool store_append(const Reading &r);
std::vector<RbItem> store_peek(size_t n, size_t max_bytes);
void store_ack(const RbItem &it);
uint32_t store_pending();
uint32_t store_dropped();
uint32_t store_corrupt();
