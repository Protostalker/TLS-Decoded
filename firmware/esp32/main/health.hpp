#pragma once
struct cJSON;
void health_start();                 // soft watchdog task
cJSON *health_heartbeat_json();      // caller owns
const char *health_reset_reason();
