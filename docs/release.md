# SSHNet Share Release Guide

Date: 2026-12-23

This guide covers the Windows release `0.1.5`. The previous public release is `0.1.4`.

## Versioning

Use `-dev.N` for internal builds and `-rc.N` for candidates. The public patch version advances when a stable release is ready. Leave active shares running until a maintenance window before you replace an installed version.

## Release Shape

- Stable tag `v0.1.5` after separate approval
- Candidate tags such as `v0.1.6-rc.1`, published as prereleases
- Windows x64 NSIS installer
- Tauri v2 updater with signed release artifacts
- PolyForm Noncommercial License 1.0.0
- GitHub Actions workflow [release.yml](../.github/workflows/release.yml)

## Version Files

Set the full semantic version without a leading `v` in the following locations.

| File | Field |
| --- | --- |
| `package.json` | `version` |
| `package-lock.json` | Root version and the root package entry |
| `src-tauri/Cargo.toml` | Application package version |
| `src-tauri/Cargo.lock` | Version of the `sshnet-share` package |
| `src-tauri/tauri.conf.json` | `version` |

The Help panel reads the package version through [appInfo.ts](../src/lib/appInfo.ts). Playwright compares the manifests, lockfiles and displayed version. Check the Windows product version string because a numeric file version alone cannot distinguish the candidate from a stable build.

## Updater Configuration

`src-tauri/tauri.conf.json` currently has:

- `bundle.targets: ["nsis"]`
- `bundle.createUpdaterArtifacts: true`
- updater public key in `plugins.updater.pubkey`
- passive Windows install mode
- release endpoint:
  `https://github.com/superheroYu/sshnet-share/releases/latest/download/latest.json`

The release workflow has a fail-fast guard that blocks publishing if the old placeholder endpoint reappears.

The updater signing public key is committed in `tauri.conf.json`. The private key must not be committed. The private key stored in GitHub Secrets must match the committed public key; if a new keypair is generated, update `plugins.updater.pubkey` at the same time.

Generate a signing key when needed:

```powershell
npm run tauri -- signer generate --write-keys "$env:USERPROFILE\.tauri\sshnet-share-updater.key"
```

Store the private key content in GitHub Secrets:

- `TAURI_SIGNING_PRIVATE_KEY`
- `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`. The workflow stops if it is empty, so the release key must have a password.

For local updater artifact builds, load the private key into the environment:

```powershell
$env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"
$env:TAURI_SIGNING_PRIVATE_KEY = Get-Content "$env:USERPROFILE\.tauri\sshnet-share-updater.key" -Raw
$env:TAURI_SIGNING_PRIVATE_KEY_PASSWORD = "<your key password or empty string>"
npm run tauri build -- --ci --runner "$env:USERPROFILE\.cargo\bin\cargo.exe"
Remove-Item Env:\TAURI_SIGNING_PRIVATE_KEY
Remove-Item Env:\TAURI_SIGNING_PRIVATE_KEY_PASSWORD
```

## GitHub Actions Release Workflow

Only `vX.Y.Z` and `vX.Y.Z-rc.N` tags trigger `.github/workflows/release.yml`. Internal `-dev.N` tags do not start a release.

The workflow runs on `windows-latest` and performs:

1. Checkout.
2. Check that the tag is a stable or candidate version and equals every version field listed under [Version Files](#version-files).
3. Node setup.
4. Rust `1.95.0` setup with clippy.
5. `npm ci`.
6. Release guard for endpoint placeholders, the updater signing key and its password.
7. Playwright Chromium install.
8. `npm run build`.
9. `cargo test --locked`.
10. `cargo clippy --all-targets --locked -- -D warnings`.
11. `npm run test:e2e`.
12. Tauri NSIS build through `tauri-apps/tauri-action@fce9c6108b31ea247710505d3aaaa893ee6768d4`.
13. Upload installer, updater artifacts, and `latest.json` to a draft GitHub Release.

The workflow creates a draft. A tag containing `-rc.` is also marked as a prerelease. If a release for the tag already exists, the action reuses it and keeps its current flags, so check them before publishing. Inspect the assets before publishing. Keep candidates off the stable Latest channel.

## Unsigned Windows Builds

These early builds lack Windows code signing.

Release notes must clearly say:

- Windows may show Unknown Publisher.
- Windows SmartScreen may warn before installation.
- Users should only install builds from the official release page or a maintainer-confirmed channel.

Do not imply that updater signing is the same as Windows code signing. The updater signature protects update artifacts. It does not remove Unknown Publisher prompts from the installer.

## Licensing And Security

- `LICENSE` uses PolyForm Noncommercial License 1.0.0 with required notices.
- Commercial use requires separate authorization from superheroYu through GitHub Issues.
- `SECURITY.md` is the current reporting policy. Do not request secrets, raw diagnostic bundles, or unredacted host/user details in public issues.

## Release Checklist

1. Confirm that the version is the one to release and that the updater endpoint still points to the public repository.
2. Run the [verification commands](stability-0.1.5.md#verification). Review the [local package guide](package-build.md) and [smoke checklist](smoke-test.md).
3. Confirm that the source and release notes have been reviewed and that the repository contains no signing secrets.
4. Only after approval to publish, tag the reviewed commit.

```powershell
git tag -a v0.1.5 -m "SSHNet Share v0.1.5"
git push origin refs/tags/v0.1.5
```

5. Inspect the draft installer, updater signature and `latest.json`. Check that the metadata refers to the same version and file, and verify the signature with the committed public key. Keep a candidate marked as a prerelease.
6. Test installation on an isolated Windows machine, including the [upgrade from `0.1.4`](stability-0.1.5.md#upgrade-notes-for-014). Keep the production client closed on that machine.
7. For the promotion of a candidate, first change all version fields to the stable version, update the changelog and repeat verification. Tag the reviewed stable commit only after approval. Build fresh artifacts from that commit.
8. Verify the stable draft and publish it as Latest. Check the public updater endpoint and the installation path from the previous stable release.
