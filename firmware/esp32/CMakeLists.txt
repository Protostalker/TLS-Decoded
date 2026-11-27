# TLS-Decoded edge device firmware (ESP32, ESP-IDF 5.3+).
# Build:  idf.py set-target esp32 && idf.py build
# Version comes from version.txt and is embedded in the image (the cloud
# reads it on upload, and the device reports it in every heartbeat).
cmake_minimum_required(VERSION 3.16)

file(STRINGS "${CMAKE_CURRENT_LIST_DIR}/version.txt" PROJECT_VER LIMIT_COUNT 1)
string(STRIP "${PROJECT_VER}" PROJECT_VER)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(tls_edge)
