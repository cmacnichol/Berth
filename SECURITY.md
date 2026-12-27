# Security

Report a security problem as a [GitHub issue](https://github.com/cmacnichol/Berth/issues/new). There is no private channel: everyone can read the report at once, also before there is a fix.

- Say which version you run (`berth --version`), what somebody could do, and how to repeat it.
- Leave out real keys, tokens, host names, addresses, and the text of requests and answers. Replace a key that was exposed before you report.
- Fixes are made on `main` and come with the next release. Earlier releases are not patched.

Berth is meant for a network you trust. It has inference keys for clients and an admin key for the operator, and no user accounts. It speaks plain HTTP: put a reverse proxy with HTTPS in front of it where others can read the traffic. The rights that Berth's account needs are in [docs/configuration.md](docs/configuration.md#files-and-accounts), and what the engines themselves keep of requests is in ["What engines keep of requests"](docs/configuration.md#what-engines-keep-of-requests).
