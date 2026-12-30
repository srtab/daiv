# Security

DAIV runs an agent against other people's repositories with their credentials. Every rule
here fails closed: when the configuration a check needs is missing, the request is refused.

## Rules

1. **A shell exists only in a sandbox.** The agent gets a `bash` tool only when its
   `Workspace` has a sandbox session; a disk run has none. No code path runs
   repository-supplied commands, scripts or hooks on the DAIV host. A plugin's hooks are such
   commands: they run only through the run's sandbox session, a run without one runs none, and
   its session says so. When a plugin whose hooks may have run in a sandbox is not in the next
   run's set, that run gets a fresh one. A hook gets no sensitive option's value. It can
   block a tool call, and rewrite one that acts in the sandbox; it never lifts one of DAIV's
   limits. It is no security boundary itself, since code in the sandbox can change its files.
   _Prevents_: untrusted repository code running with DAIV's credentials and network.
2. **Egress is deny-by-default.** A sandbox environment without an `egress_policy` runs
   network-isolated (`SandboxEnvironment.is_networked`). Outbound access exists only through
   the environment's allow-list, enforced by the egress proxy; there is no unrestricted mode.
   DAIV adds the repository's own git platform at runtime so a run can clone and publish, and
   every other host is the operator's to allow: by name, or with an environment's **Package
   registries** switch. That switch opens the list in `daiv/core/sandbox/registries.py`,
   which holds exact hosts that serve packages, never a wildcard, and allows them `GET`,
   `HEAD` and `OPTIONS` only. A rule limited to a path allows every method, so the list has
   one only for a path the registries' security audits post to, or for a registry's own
   bucket on a host where anyone can own one, and DAIV sends it only to a sandbox known to
   enforce paths. A host the environment's own rules match gets nothing from the list.
   _Prevents_: an agent exfiltrating code or secrets, or fetching what the operator never
   approved.
3. **Least privilege, shortest life.** Git credentials are minted per repository where the
   platform allows it (GitLab project access tokens,
   `daiv/codebase/clients/gitlab/clone_tokens.py`), and a publish mints a fresh one
   (`Workspace.authenticated_git`). A new integration requests the narrowest scope that works.
   _Prevents_: a credential copied out of a workspace reaching the full API or other projects.
4. **Secrets stay out of every output.** No secret reaches a log line, a Sentry event, an
   agent transcript, a tool result the agent sees, an API response or a rendered page.
   _Prevents_: credential disclosure through diagnostics or the agent itself.
5. **Authenticate before parsing.** Webhooks verify the token or signature before reading the
   payload, and an unset secret rejects every request; the `webhooks.E001` and `webhooks.E002`
   system checks fail startup until the active platform's secret is set. A new inbound path
   follows the same pattern. _Prevents_: an unauthenticated request triggering git-platform
   API calls or an agent run.
6. **Access mirrors the platform.** A person sees a repository only with platform read access,
   and starts runs, chats or schedules on it only with write access
   (`daiv/codebase/authorization.py`); admins are exempt. A service account reaches only the
   repositories that its admin-kept list names and that DAIV's fresh repository catalog holds;
   the list narrows the bot user's access and never widens it, and the account sees only the
   sessions it owns. A denied repository answers as not found. Every new entry point that names
   a repository checks access before acting.
   _Prevents_: users listing, or running the agent against, repositories they cannot reach on
   the platform, and a service account's key reaching every repository the bot user reaches or
   reading people's sessions.
7. **Key exchange is hybrid post-quantum.** TLS offers `X25519MLKEM768` first and keeps the
   classical groups as fallback, in both directions: the images stay on an OpenSSL 3.5+ base,
   and no code, image or documented configuration pins a classical-only TLS group list or SSH
   `KexAlgorithms`. _Prevents_: traffic carrying repository code, prompts and credentials
   being recorded now and decrypted once a quantum computer breaks X25519.
8. **Stored secrets go through `core.encryption`.** A secret is stored only in an
   `_<name>_encrypted` column through the encrypted-field descriptors. Each value names its
   format in a header, an unknown header fails closed, and readers keep a format until
   `reencrypt_secrets` has rewritten it everywhere. Tests cover the round trip, every format
   still read, tampering and an unknown header. _Prevents_: secrets left unreadable by a
   format change, or encrypted by a second scheme no re-encryption reaches.
9. **Cryptography comes from vetted libraries.** No hand-written primitive, KDF, padding or
   comparison: the standard library, pyca/cryptography or the platform TLS stack. New code
   uses AES-256-GCM or ChaCha20-Poly1305, SHA-384 or above for a new security hash (SHA-256
   where a protocol fixes it, as in webhook HMACs) and `secrets` or `os.urandom` for
   randomness. MD5, SHA-1, DES, RC4, ECB and TLS below 1.2 serve no security purpose, and
   RSA, ECDSA or EdDSA in new code needs a reason in review. _Prevents_: home-grown or broken
   cryptography, and quantum-vulnerable signatures nobody chose on purpose.
10. **Accounts are granted, and admin is a role.** Email and password signup stays off
    (`AccountAdapter.is_open_for_signup`); an account comes from an admin, or from an OAuth
    sign-in that `SocialAccountAdapter` admits. A service account comes only from an admin,
    authenticates only with its API keys (`AccountAdapter.pre_login` refuses it), and never
    holds the admin role. Admin-only pages and endpoints check `user.is_admin`, the `admin`
    role (`AdminRequiredMixin` for views), never `is_staff` or `is_superuser`. _Prevents_:
    anyone who finds the sign-in page registering, admin pages open to a user whose role is
    member, and a service account's key opening a browser session or an admin page.
11. **Run artifacts and a skill's files never run in DAIV's origin.** Their `content_type` derives
    from the file extension, never the bytes, and the raw endpoints serve them with `nosniff` and a
    `sandbox` CSP (`daiv/core/untrusted_files.py`). A skill's files, which any member can upload, or
    install in a plugin, and an admin opens, also run no script and load nothing remote, and their
    Markdown is formatted by `daiv/core/untrusted_markdown.py`, never by `render_markdown`. A plugin
    skill's page shows only the files under the skill's folder, and its raw endpoint serves only
    images. A new viewer kind or raw endpoint keeps all of it. _Prevents_: HTML or SVG written by
    the agent or another member running script with the viewer's session.
