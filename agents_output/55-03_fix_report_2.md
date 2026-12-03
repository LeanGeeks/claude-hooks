# 55-03 fix report 2 (LOW-1)
Cases added (push and pull, each refused with insecure_relay_url, opener never called) in test_bearer_not_sent_over_plain_http_to_a_remote_host: http://localhost.evil.com, http://127.0.0.1.nip.io, http://127.0.0.1@evil.com/, http://evil.com#@127.0.0.1. Existing allowed cases kept.
http://[::1].evil.com omitted: urlsplit raises "Invalid IPv6 URL", so it does not parse.
Mutation (accept hostnames starting with "localhost"): module failed on the localhost.evil.com subtest. limits_lib.py restored from cp backup; cmp identical; git diff --stat empty.
Final: unit_limits_lib, 64 tests, OK. limits_lib.py untouched.
