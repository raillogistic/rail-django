# Authentication and MFA

Rail Django ships JWT-based authentication, cookie support, and MFA helpers.
This page documents the auth contracts that exist in the current extension
implementation.

## Authentication architecture

GraphQL auth is provided by `rail_django.extensions.auth` and MFA flows are
provided by `rail_django.extensions.mfa`.

Core auth mutations exposed by `AuthMutations`:

- `login`
- `verifyMfaLogin`
- `refreshToken`
- `revokeSession`
- `revokeAllSessions`
- `logout`

Core auth queries:

- `me`
- `viewer`

## Enable authentication

Use schema and security settings, then include Django authentication middleware.

```python
RAIL_DJANGO_GRAPHQL = {
    "schema_settings": {
        "authentication_required": True,
    },
    "security_settings": {
        "enable_authentication": True,
    },
}

MIDDLEWARE = [
    # ...
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "rail_django.middleware.auth.GraphQLAuthenticationMiddleware",
]
```

## Login and token refresh

Example login mutation:

```graphql
mutation Login($username: String!, $password: String!) {
  login(username: $username, password: $password) {
    ok
    token
    refreshToken
    mfaRequired
    mfaSetupRequired
    ephemeralToken
    errors
  }
}
```

Example refresh mutation:

```graphql
mutation Refresh($refreshToken: String) {
  refreshToken(refreshToken: $refreshToken) {
    ok
    token
    refreshToken
    expiresAt
    errors
  }
}
```

## JWT settings

The auth extension reads these settings directly:

```python
JWT_SECRET_KEY = "<secret>"  # defaults to Django SECRET_KEY
JWT_ACCESS_TOKEN_LIFETIME = 3600
JWT_REFRESH_TOKEN_LIFETIME = 86400
JWT_ROTATE_REFRESH_TOKENS = True
JWT_REFRESH_REUSE_DETECTION = True
JWT_REFRESH_TOKEN_CACHE = "default"  # defaults to RAIL_DJANGO_SHARED_CACHE
JWT_REFRESH_GRACE_SECONDS = 30  # two tabs may refresh with the same token
JWT_INCLUDE_PERMISSIONS = True

JWT_AUTH_COOKIE = "jwt"
JWT_REFRESH_COOKIE = "refresh_token"
JWT_COOKIE_SECURE = True
JWT_COOKIE_SAMESITE = "Lax"
```

Set `JWT_INCLUDE_PERMISSIONS = False` for cookie authentication when permission
snapshots would exceed browser cookie or HTTP header limits. Permissions remain
available in login/refresh responses and the `me` query; authorization continues
to resolve the authenticated user's permissions on the server. Clients using
compact tokens must obtain permissions from these responses rather than decode
them from the access token. The default preserves existing token claims.

## MFA login flow

When MFA is required for a user, `login` returns `mfaRequired: true` and an
`ephemeralToken`. Complete login with:

```graphql
mutation VerifyMfa($code: String!, $ephemeralToken: String!) {
  verifyMfaLogin(code: $code, ephemeralToken: $ephemeralToken) {
    ok
    token
    refreshToken
    errors
  }
}
```

MFA policy and behavior are controlled by `MFA_*` settings, including:

- `MFA_ENABLED`
- `MFA_REQUIRED_FOR_ALL_USERS`
- `MFA_REQUIRED_FOR_STAFF`
- `MFA_TOTP_VALIDITY_WINDOW`
- `MFA_BACKUP_CODES_COUNT`
- `MFA_SMS_MAX_ATTEMPTS`
- `MFA_SMS_TOKEN_VALIDITY`

Backup codes are returned once during setup or regeneration, stored as
password hashes, and consumed atomically. They cannot be retrieved later.
SMS challenges need a cache shared by every web worker (see below). A missing SMS provider fails
closed; development token logging requires both `DEBUG = True` and
`MFA_SMS_LOG_TOKENS = True`.

During login, `ephemeralToken` lets a user without any authenticator enrol the
first one. It is refused when an active device exists.

## Session revocation

A session is one login: its access and refresh tokens share an id, the `sid` claim.

- `logout` ends the current session.
- `revokeSession(sessionId: String!)` ends one session.
- `revokeAllSessions` ends every session of the user.

Changing the password or deactivating the account ends every session too. The user
is read from the database on each request, so this applies immediately.

### Several web workers

Revocations live in a cache that every worker must share. If `default` is a
per-process cache (`LocMemCache`), name a shared one:

```python
RAIL_DJANGO_SHARED_CACHE = "shared"
```

It is used for revoked sessions, MFA challenges, permission changes and background
job status. Rate limits use `default`.

## Current user query

Use `me` (or `viewer`) to fetch authenticated user data plus permissions and
roles resolved by the extension.

```graphql
query Me {
  me {
    id
    username
    permissions
    roles { name }
  }
}
```

## Next steps

Continue with [permissions](./permissions.md) and
[audit logging](../extensions/audit-logging.md).
