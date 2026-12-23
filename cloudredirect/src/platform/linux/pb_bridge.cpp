#include "pb_bridge.h"

#include <google/protobuf/message_lite.h>
#include <climits>
#include <cstddef>

extern "C" int cr_pb_byte_size(void* msg) {
    if (!msg) return -1;
    auto* m = static_cast<google::protobuf::MessageLite*>(msg);
    const size_t n = m->ByteSizeLong();
    if (n > static_cast<size_t>(INT_MAX)) return -1;
    return static_cast<int>(n);
}

extern "C" int cr_pb_serialize(void* msg, unsigned char* out, int cap) {
    if (!msg || !out || cap <= 0) return -1;
    auto* m = static_cast<google::protobuf::MessageLite*>(msg);
    const size_t n = m->ByteSizeLong();
    if (n > static_cast<size_t>(cap) || n > static_cast<size_t>(INT_MAX)) return -1;
    if (!m->SerializeToArray(out, static_cast<int>(n))) return -1;
    return static_cast<int>(n);
}

extern "C" int cr_pb_parse(void* msg, const unsigned char* data, int len) {
    if (!msg || !data || len <= 0) return 0;
    auto* m = static_cast<google::protobuf::MessageLite*>(msg);
    return m->ParseFromArray(data, len) ? 1 : 0;
}
