# Elysia Easy Anti-Cheat v2 (`elysian-eac`) HSM CA Ceremony & Enrollment Dossier

> **ZERO SECRETS POLICY:** This template contains **no** private keys,
> certificates, hardware serials, recovery phrases, or partner API tokens.
> All `[TBD — offline HSM]` fields are completed out-of-band during an
> air-gapped signing ceremony.

## 1. Offline HSM Root & Signing CA Ceremony Checklist

- [ ] Air-gapped workstation booted from verified read-only media (network interfaces physically absent).
- [ ] Minimum two-person custody witnesses recorded: `[TBD — offline HSM]`.
- [ ] FIPS 140-3 Level 3 (or equivalent) HSM initialized with quorum M-of-N (`>= 2-of-3`).
- [ ] Root CA keypair generated inside HSM (non-exportable):
  - Algorithm: RSA-4096 or ECDSA P-384 (`[TBD — offline HSM]`)
  - Subject / Serial / NotBefore / NotAfter: `[TBD — offline HSM]`
  - Public cert SHA-256 fingerprint: `[TBD — offline HSM]`
- [ ] Intermediate UKI Signing CA issued (constrained EKUs: Code Signing / UEFI db):
  - Public cert SHA-256 fingerprint: `[TBD — offline HSM]`
- [ ] Anti-rollback epoch initialized (`ca-min-epoch = 1`).
- [ ] Offline CRL published and signed with `nextUpdate` rotation schedule documented.
- [ ] Ceremony transcript signed by witnesses and archived offline (public artifacts only committed to release infra).

## 2. Epic Games EAC v2 Partner Enrollment Dossier Template

| Field | Value |
| --- | --- |
| Distribution / OS | Elysia (`elysian-eac` opt-in profile) |
| Maintainer / Contact | `[TBD — partner portal]` |
| Kernel Baseline | `lockdown=integrity` (or `confidentiality`), `module.sig_enforce=1`, `kexec_load_disabled=1`, `iommu.passthrough=0` |
| Bootloader / UKI | Sprout (`[security.eac]` `mode = "enforce"`), UEFI Secure Boot required |
| TPM2 PCR Binding | PCRs `0, 2, 4, 7, 11, 14` (`mask = 0x4895`) |
| BPF LSM Policy | `crates/eac-lockdown` (`#![forbid(unsafe_code)]`, monotonic lockdown, unsigned module/BPF/kexec/devmem denied, protected-game ptrace denied) |
| Public Signing CA Cert | `[TBD — attach public X.509 only; NEVER private keys]` |
| Reproducible Build Evidence | Release build SHA-256 manifest + SBOM (`[TBD — per release tag]`) |
| Readiness Oracle Artifact | Output of `curie-eac-oracle plan` / `run --backend <target>` |
| Open Hardware / Partner Items | `[hardware-blocked]` live signed-UKI TPM2 attestation & Epic Games EAC v2 partner validation |

## 3. Pre-Submission Verification

- [ ] `curie-eac-oracle self-test` reports `6/6 pass` (`reference-model-only`).
- [ ] `crates/eac-lockdown` unit tests, strict-provenance Miri, and Kani proofs pass with zero `kani::assume`.
- [ ] Sprout `[security.eac]` profile validation passes with `mode = "enforce"`.
- [ ] Repository scan confirms zero `.key`, `.pem`, `.pfx`, or enrollment token files present.
