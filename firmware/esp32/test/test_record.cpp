// Host unit test for main/record.cpp (reading serialization).
//   g++ -std=c++17 -fsanitize=address,undefined -I../main test_record.cpp ../main/record.cpp -o t && ./t
#include <cassert>
#include <cstdio>
#include "record.hpp"
int main(){ Reading r; r.boot=7; r.seq=42; r.ts=1795000000; r.uptime_ms=123456; r.duration_ms=900; r.ok=true; r.cmd="I20100"; r.error=""; r.raw=std::string("\x01I20100\r\nTANK\x03",15);
 auto v=reading_encode(r,4000); Reading o; assert(reading_decode(v.data(),v.size(),o)); assert(o.boot==7&&o.seq==42&&o.ts==r.ts&&o.raw==r.raw&&o.cmd=="I20100"&&o.ok);
 r.raw=std::string(5000,'x'); v=reading_encode(r,4000); assert(v.size()==4000); assert(reading_decode(v.data(),v.size(),o)); assert(o.raw.size()==4000-(v.size()-o.raw.size()));
 assert(!reading_decode(v.data(),10,o)); puts("record ok"); }
