# HandWare for 68k Macs, built with Retro68 (github.com/autc04/Retro68):
#
#   mkdir build && cd build
#   cmake .. -DCMAKE_TOOLCHAIN_FILE=$HOME/Retro68-build/toolchain/m68k-apple-macos/cmake/retro68.toolchain.cmake
#   make
#
# HandWare.bin and HWUpdater.bin are MacBinary files.

cmake_minimum_required(VERSION 3.10)
project(HandWare C)

add_application(HandWare
    qdclient_net.c mactcp.c music.c midi.c nest.c tune.c film.c direct.c glass.c
    handware.r
    CREATOR "HWre")

# The rescue program: fetches a fresh HandWare from the server, for when HandWare itself won't start.
add_application(HWUpdater
    hwupdater.c mactcp.c
    hwupdater.r
    CREATOR "HWup")

set_target_properties(HandWare  PROPERTIES COMPILE_OPTIONS "-O2;-ffunction-sections" LINK_FLAGS "-Wl,-gc-sections -Wl,--mac-single")
set_target_properties(HWUpdater PROPERTIES COMPILE_OPTIONS -ffunction-sections       LINK_FLAGS "-Wl,-gc-sections -Wl,--mac-single")
