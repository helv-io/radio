# Sign-in and invites

The app owns its login. There is no forward-auth middleware in front of it.

- **OIDC** against Authelia: authorization code flow with PKCE (S256), state and nonce. The client is confidential
  (client_secret_basic). The listener is the ID token's preferred_username, which is the same lldap uid the old
  Remote-User header carried, so every library stays where it was.
- **Session**: the app's own HMAC-signed cookie (radio_session, HttpOnly, Secure, SameSite=Lax, 30 days). The key is
  generated once into /data/session_secret. /auth/logout clears it and ends the Authelia session too.
- **Gate**: everything outside /s/, /t/, /auth/, /static/, /sw.js, /manifest.webmanifest and /healthz needs a
  session. /api/ and /media/ answer 401, pages redirect to /auth/login?next=... Public /healthz leaves out worker
  names unless the caller is signed in or is the container's own healthcheck.
- **Login page** (/auth/login): a signed-out visitor sees "Login with OIDC", which starts the OIDC flow at
  /auth/oidc, and a QR code to sign in with another device.
- **Sign in with another device** (app/pair.py): the waiting screen calls POST /auth/pair/start and gets a QR code,
  an 8-character code and a device secret in the HttpOnly cookie radio_pair. The QR opens /auth/pair/<scan token>
  (256-bit); the typed code goes to /auth/pair?code=. A phone that isn't signed in goes through OIDC first and
  lands back on the approve screen ("Sign in this LG TV?", Approve / Deny). Only a signed-in listener can approve,
  and the new session is that listener's, with the usual 30 days. Pairings last 5 minutes, are decided once and
  claimed once. The waiting screen polls GET /auth/pair/status every 2 seconds. Only hashes are stored (table
  pairings). Starts, polls, code lookups and decisions are rate-limited per visitor (Cloudflare's CF-Connecting-IP), with an overall cap on typed-code lookups.

- **Invites** (Settings, owner only): single-use links that last 1, 3 or 7 days, listed with copy, share and revoke.
  The invitee picks a listener name, email and password at /auth/invite/<token>. The app creates the account in
  lldap (GraphQL createUser, then the LDAP Password Modify extended operation, since lldap passwords are OPAQUE),
  adds RADIO_LLDAP_GROUPS if set, and sends them to the normal sign-in. Names already on the station or reserved
  (guest, admin, ...) are refused. The email is where Authelia sends second-factor enrollment and resets.

## Environment (host .env, never the repo)

| Variable | Meaning |
| --- | --- |
| RADIO_OIDC_CLIENT_ID | Turns OIDC mode on (e.g. radio). Without it the app trusts RADIO_USER_HEADER (tests and local dev only). |
| RADIO_OIDC_CLIENT_SECRET | The client secret whose argon2 digest is in Authelia |
| RADIO_OIDC_ISSUER | Authelia's URL, e.g. https://auth.example.com |
| RADIO_PUBLIC_URL | This app's URL; the redirect URI is RADIO_PUBLIC_URL/auth/callback |
| RADIO_LLDAP_URL, RADIO_LLDAP_LDAP | lldap's HTTP and LDAP addresses (defaults http://lldap:17170, ldap://lldap:389) |
| RADIO_LLDAP_BASE_DN | e.g. dc=example,dc=com |
| RADIO_LLDAP_ADMIN_USER, RADIO_LLDAP_ADMIN_PASSWORD | An lldap admin, for invites |
| RADIO_LLDAP_GROUPS | Optional comma list of groups new listeners join |

## Authelia client

    - client_id: radio
      client_name: Radio
      require_pkce: true
      pkce_challenge_method: S256
      claims_policy: default
      consent_mode: implicit
      authorization_policy: radio
      client_secret: <argon2 digest>
      redirect_uris:
        - https://radio.example.com/auth/callback
      scopes:
        - openid
        - profile
        - email
        - groups

with an authorization policy that keeps one factor on the home network and two factors elsewhere:

    authorization_policies:
      radio:
        default_policy: two_factor
        rules:
          - policy: one_factor
            networks:
              - internal
