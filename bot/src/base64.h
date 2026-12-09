// Base64 encoding and decoding for audio sent between the bridge and Python.
#pragma once

#include <string>
#include <vector>

inline std::string Base64Encode(const char* data, size_t length)
{
    static const char kTable[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out;
    out.reserve(((length + 2) / 3) * 4);
    for (size_t i = 0; i < length; i += 3) {
        unsigned int b0 = (unsigned char)data[i];
        unsigned int b1 = i + 1 < length ? (unsigned char)data[i + 1] : 0;
        unsigned int b2 = i + 2 < length ? (unsigned char)data[i + 2] : 0;
        unsigned int triple = (b0 << 16) | (b1 << 8) | b2;
        out.push_back(kTable[(triple >> 18) & 0x3F]);
        out.push_back(kTable[(triple >> 12) & 0x3F]);
        out.push_back(i + 1 < length ? kTable[(triple >> 6) & 0x3F] : '=');
        out.push_back(i + 2 < length ? kTable[triple & 0x3F] : '=');
    }
    return out;
}

inline std::vector<unsigned char> Base64Decode(const std::string& text)
{
    auto value = [](char c) -> int {
        if (c >= 'A' && c <= 'Z') return c - 'A';
        if (c >= 'a' && c <= 'z') return c - 'a' + 26;
        if (c >= '0' && c <= '9') return c - '0' + 52;
        if (c == '+') return 62;
        if (c == '/') return 63;
        return -1;  // padding and anything else is skipped
    };
    std::vector<unsigned char> out;
    out.reserve(text.size() * 3 / 4);
    unsigned int buffer = 0;
    int bits = 0;
    for (char c : text) {
        int v = value(c);
        if (v < 0)
            continue;
        buffer = (buffer << 6) | (unsigned int)v;
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            out.push_back((unsigned char)((buffer >> bits) & 0xFF));
        }
    }
    return out;
}
