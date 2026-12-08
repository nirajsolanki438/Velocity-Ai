# Strict Identity & Claims Benchmark (v3 vs v2)

## Processing, VRAM & Retry Telemetry
- **Idle VRAM:** `32 MiB` -> Final after cleanup: `32 MiB`
- **`gemma3:4b` Peak VRAM:** `3808 MiB` (cold Clip 1: `9.601s`, steady avg: `4.14s/clip`, unload: `0.03s`)
- **`qwen2.5:7b` Peak VRAM:** `4140 MiB` (compose: `24.81s`, retries: `5.76s`, unload: `0.027s`)
- **CPU `InsightFace` Total:** `19.816s` (`0 MB` VRAM)
- **Validator Telemetry:** Pass1 valid=`7/8`, Retries=`1` (succeeded=`1`), Deterministic fallbacks=`0`, **Final Approved Valid=`8/8`**

## v2 vs Strict v3 Caption Comparison

| Clip | Confirmed IDs | Benchmark v2 Hook (`v2_status`) | v3 Pass 1 (`reason`) | **v3 Final Approved Hook** (`path`) |
|---:|---|---|---|---|
| **1** | `N3on` | N3on's quality check 😂 (`ok`) | N3on smiles in the car 😂 (`ok`) | **N3on smiles in the car 😂** (`pass1_approved`) |
| **2** | `N3on` | N3on's scream heard inside 🥀 (`ok`) | N3on looks serious in the car. (`ok`) | **N3on looks serious in the car.** (`pass1_approved`) |
| **3** | `N3on` | N3on's phone show 🥀 (`ok`) | N3on screams in the car 😭 (`ok`) | **N3on screams in the car 😭** (`pass1_approved`) |
| **4** | `N3on` | N3on's reaction to something 💀 (`ok`) | N3on smells good, N3on. (`duplicate_self_identity:N3on`) | **Two people smell good, 🔥** (`retry_approved`) |
| **5** | `N3on` | N3on's sudden scream caught everyone off guard 😭 (`unverified_directional_claim`) | N3on's sudden scream. (`ok`) | **N3on's sudden scream.** (`pass1_approved`) |
| **6** | `N3on` | N3on and Nevaeh both reacted to something funny 🥀 (`ok`) | N3on's Christmas surprise 😂 (`ok`) | **N3on's Christmas surprise 😂** (`pass1_approved`) |
| **7** | `N3on` | N3on surprised Nevaeh with a gift 💀 (`ok`) | N3on's gift exchange ❤️ (`ok`) | **N3on's gift exchange ❤️** (`pass1_approved`) |
| **8** | `N3on` | N3on shared a joke with the girls 🔥 (`ok`) | N3on's prank announcement 😂 (`ok`) | **N3on's prank announcement 😂** (`pass1_approved`) |