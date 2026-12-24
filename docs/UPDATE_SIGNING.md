# Update signing

Flint's in-app updater downloads a new `flint.exe` and asks you to run it.
A checksum from the same server as the executable proves nothing if that
server is compromised, so an update is only offered when the release
publishes a manifest signed by a pinned Flint release key, and the
downloaded executable matches the length and SHA-256 in that signed
manifest.

The verification code is `core/update_manifest.py`; the pinned public keys
are in `core/update_keys.py`. The client contains **public keys only**.

## Manifest format

`flint-update.json` is canonical JSON (sorted keys, no whitespace):

```json
{"alg":"rsa-sha256","asset":"flint.exe","key_id":"flint-release-1","length":<exact byte length>,"sha256":"<64 hex>","tag":"v2.1.10"}
```

`length` must be the exact byte length of the executable being signed; it is
shown as a placeholder above. `flint-update.json.sig` contains the base64 RSA
PKCS#1 v1.5 SHA-256 signature of those exact bytes. Verification also
refuses:

- an unknown `key_id` or unsupported `alg`,
- a manifest whose `tag` does not match the release that was checked,
- a version that is not strictly newer than the running one (rollback),
- an executable whose length or digest differs from the manifest.

With no key configured, every update is refused (fail closed).

## 1. Create a production key pair (offline)

Run this on an offline, trusted Windows machine. It uses the .NET RSA
implementation (a cryptographically secure RNG), never Flint code.

```powershell
# 3072-bit RSA. Keep the resulting file offline; never put it in the repo.
$rsa = [System.Security.Cryptography.RSA]::Create(3072)
$p = $rsa.ExportParameters($true)
function Hex([byte[]]$bytes) { ($bytes | ForEach-Object { $_.ToString('x2') }) -join '' }
@(
  "n=0x$(Hex $p.Modulus)",
  "e=0x$(Hex $p.Exponent)",
  "d=0x$(Hex $p.D)"
) | Set-Content -Path "$env:USERPROFILE\flint-update-signing.key" -Encoding ascii
$rsa.Dispose()
```

Back the file up in a password manager or HSM-backed vault. Never commit
it, never paste it into an issue, chat or log, and never place it in the
repository or the PyInstaller bundle.

## 2. Configure the public key

The signing key's public half must be added to `core/update_keys.py` in a
release commit:

```powershell
python scripts/update_signing.py public `
  --key-file "$env:USERPROFILE\flint-update-signing.key" `
  --key-id flint-release-1
```

Paste the printed entry into `UPDATE_PUBLIC_KEYS`. This prints only the
modulus and exponent. Until this is done, the updater refuses every update.

## 3. GitHub repository settings

**Environment secrets** (Settings -> Environments -> `update-signing` ->
Environment secrets):

| Name | Value |
|---|---|
| `FLINT_UPDATE_SIGNING_KEY` | the complete contents of the key file (`n=...`, `e=...`, `d=...`) |
| `FLINT_UPDATE_KEY_ID` | the key id, e.g. `flint-release-1` |

The existing code-signing secrets (`WINDOWS_SIGNING_PFX`,
`WINDOWS_SIGNING_PASSWORD`) are separate and sign the executable itself.

**Recommended hardening (when a second trusted reviewer is available):**
create an environment named `update-signing` with required reviewers and
move the two secrets into it as environment secrets. The protected
environment then gates any job that references it, so a compromised
workflow cannot read the key without approval.

> **Current configuration (audited 2026-12-15):** the `update-signing`
> environment exists and holds both secrets; repository-level duplicates
> have been removed and `can_admins_bypass` is false. GitHub reports **no
> protection rules**, so there is no independent required reviewer. Do not
> describe this environment as reviewer-protected.

### Solo-maintainer risk acceptance

Flint currently has one maintainer and no independent reviewer. The release
process accepts these limits explicitly:

- **No independent required reviewer.** A second person cannot approve a
  deployment, so the `update-signing` and `pypi` environments have no
  reviewer gate. The workflow and tag/version checks are the only automated
  controls.
- **Admin bypass is disabled for `update-signing`.** The environment does
  not let administrators skip its rules, but with no protection rule there
  is currently nothing to bypass. The `pypi` environment has no protection
  rules and still allows admin bypass.
- **Signing secrets are environment-level only.** Repository-level
  duplicates are absent; the manifest key is available only to a job that
  names the `update-signing` environment.
- **Production signing is not proven until CI runs it.** A local self-check
  or a dry run does not prove the production key, the environment, or the
  tag pipeline works. Only a real tag build that executes `sign-manifest`
  and attaches the signed manifest counts.

This is an accepted residual risk, not a claim that the environment is
protected.

**Do not** add the key as a repository *variable*, in `env:` at workflow
level, or in any file. The release workflow writes it to a runner-temp file,
uses it, and deletes it in a `finally` block; it is never echoed.

## 4. Release workflow

`.github/workflows/publish.yml`, on a `v*` tag push:

1. `build-exe` builds and (optionally) Authenticode-signs `dist/flint.exe`
   and computes its SHA-256.
2. `sign-manifest` runs in the `update-signing` environment with
   `contents: read`. It downloads the exe artifact, writes the signing key to
   a runner-temp file, runs `scripts/update_signing.py release`, then runs
   `selfcheck` to prove the signed manifest verifies against the public key
   pinned in `core/update_keys.py`. The key file is deleted in `finally`.
   The signed files are uploaded as the `flint-update-manifest` artifact.
3. The GitHub Release job downloads and attaches `flint-update.json` and
   `flint-update.json.sig` unconditionally, creates the release as a draft,
   and publishes it only after every asset upload succeeds. Missing signing
   secrets fail the `sign-manifest` job, and a failed upload leaves the
   release as a draft rather than a visible incomplete release. The in-app
   updater refuses any release that lacks a valid signed manifest (manual
   download still works).

## 5. Key rotation and revocation

- **Rotation:** create a new key pair, add its `key_id` to
  `UPDATE_PUBLIC_KEYS` in a release, and sign manifests with the new key.
  Keep the old key in the registry while older signed manifests may exist.
- **Revocation:** remove the compromised `key_id` from
  `UPDATE_PUBLIC_KEYS` in a new release. Updates signed by it are then
  refused, including updates to versions between the compromise and the
  revocation release.
- Algorithm agility is provided by the manifest's `alg` field; only
  `rsa-sha256` is accepted today.

## 6. Test signing workflow

`.github/workflows/test-signing.yml` runs on demand and on relevant pull
requests. It generates an **ephemeral** 1024-bit test key in the runner with
.NET, signs a dummy manifest, verifies it, proves a tampered manifest is
rejected, and deletes the key. It never publishes anything and never uses a
production key.

Local equivalent:

```powershell
python scripts/update_signing.py release `
  --exe dist\flint.exe --tag v99.0.0 --key-id test-only `
  --key-file C:\path\to\ephemeral-test.key --out-dir dist
```

## 7. What remains for production

- [x] A real tag release attached the signed manifest assets: v2.1.10 ships
  `flint-update.json` / `flint-update.json.sig`, the manifest verifies against
  the pinned `flint-release-1` key, and the released `flint.exe` matches its
  signed length and SHA-256 (verified 2026-12-20).
- Confirm the private half of the pinned `flint-release-1` key is stored
  offline (or in the environment secret) and matches the public key in
  `core/update_keys.py`.
- Do not claim the environment is reviewer-protected: it has no protection
  rules. The solo-maintainer limits are recorded in step 3.
- Authenticode-sign `flint.exe` separately if a code-signing certificate is
  available. Without it, releases are unsigned and may show SmartScreen.

The signed-update chain is verified end to end; the remaining items are key
custody and code signing. Local self-checks alone would not have counted as
production validation.

## 8. Solo-maintainer repository controls

Repository and tag rulesets do not require a second person: a repository
administrator can create them without a reviewer. The safest practical
configuration for the current single-maintainer setup is:

- **Tag ruleset** targeting `v*`: restrict deletions and block force pushes,
  with no bypass actor. Published release tags then cannot be moved or
  deleted silently.
- **Branch ruleset** targeting `master`: restrict deletions and block force
  pushes. If pull requests are used, require the `test-windows` status check;
  do not require an approving review, because a solo maintainer cannot
  approve their own pull request.
- **Environment deployment policy**: restrict `update-signing` and `pypi` to
  tags matching `v*`, and keep `can_admins_bypass` false where available.
  This does not replace a reviewer, but it limits which refs can consume the
  signing key or publish a package.
- **Action pinning**: pin third-party actions (`softprops/action-gh-release`,
  `pypa/cibuildwheel`, `pypa/gh-action-pypi-publish`) to full commit SHAs.
  Official `actions/*` and `pypa/*` tags should be reviewed when they move.

These are recommendations only; this repository's settings, environments and
secrets were not changed by the audit.
