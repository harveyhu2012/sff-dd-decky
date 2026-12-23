#pragma once

// Bridge to bundled protobuf-lite 3.15.3 (same version Steamclient statically
// links). Lets CloudRedirect serialize/parse Steam's protobuf message objects
// without locating internal (stripped) helper functions in steamclient.so.
#ifdef __cplusplus
extern "C" {
#endif

int cr_pb_byte_size(void* msg);
int cr_pb_serialize(void* msg, unsigned char* out, int cap);
int cr_pb_parse(void* msg, const unsigned char* data, int len);

#ifdef __cplusplus
}
#endif
