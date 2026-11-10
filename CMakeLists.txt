cmake_minimum_required(VERSION 3.16)

# Firmware version shown in /api/status; override for test images: idf.py -DP4DOME_VER=0.2.1 ...
if(NOT DEFINED P4DOME_VER)
    set(P4DOME_VER "0.3.13")
endif()
set(PROJECT_VER ${P4DOME_VER})

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(p4_dome)
