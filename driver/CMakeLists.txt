cmake_minimum_required(VERSION 3.20)
project(SecurePhoneCamDriver LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# Link MSVC runtime statically (/MT in Release, /MTd in Debug) so the DLL runs
# on any Windows 10/11 PC without requiring Visual C++ Redistributable.
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")

add_library(SecurePhoneCamDriver SHARED
    SecurePhoneCamDriver.cpp
    SecurePhoneCamDriver.def
)

target_link_libraries(SecurePhoneCamDriver PRIVATE
    strmiids
    ole32
    oleaut32
    advapi32
    uuid
)

set_target_properties(SecurePhoneCamDriver PROPERTIES
    PREFIX ""
    OUTPUT_NAME "SecurePhoneCamDriver"
)
