# Refined Visual Hook Benchmark (Option 1 — Transcript-Blind Gemma3:4b + Spatial InsightFace)

## Hardware & Latency Metrics
- **Idle VRAM:** `32 MiB` -> Final after unload: `32 MiB`
- **CPU Spatial InsightFace total (`24` frames):** `18.717s` (`2.34s/clip`, **0 MB GPU VRAM**)
- **Blind `gemma3:4b` (`Q4_K_M`, `num_ctx=2560`):** Clip 1 cold `9.601s` (load `5.538s`), Steady Clips 2-8 avg `4.1s/clip`, Peak VRAM **`3808 MiB`**, Unload **`0.038s`**
- **`qwen2.5:7b` Hook Compose (`num_ctx=4096`):** `26.57s` total (`3.32s/clip`), Peak VRAM **`4140 MiB`**, Final Unload **`0.033s`**

## 3-Way Caption Comparison

| Clip | Window | Qwen Text-Only | Previous Gemma (w/ Transcript Bleed) | **Refined (Blind Gemma + Spatial InsightFace + Qwen)** | Validator |
|---:|---|---|---|---|---|
| **1** | `201-230s` | N3on's rant got Nevaeh. | N3on's rant got real 😂 | **N3on's quality check 😂** | `ok` |
| **2** | `251-280s` | N3on got screamed at. | N3on got a shocker 🔥 | **N3on's scream heard inside 🥀** | `ok` |
| **3** | `366-395s` | Nevaeh's high-volume scream. | N3on's reactions got loud 😭 | **N3on's phone show 🥀** | `ok` |
| **4** | `853-877s` | N3on's item made Nevaeh react. | N3on did that to Nevaeh ❤️ | **N3on's reaction to something 💀** | `ok` |
| **5** | `136-165s` | N3on did that scream 😭 | N3on's sudden scream 😭 | **N3on's sudden scream caught everyone off guard 😭** | `unverified_directional_claim` |
| **6** | `1787-1818s` | Nevaeh's Christmas shock. | N3on caught Nevaeh off guard 🥀 | **N3on and Nevaeh both reacted to something funny 🥀** | `ok` |
| **7** | `1091-1110s` | N3on's confession made Nevaeh blush. | N3on's confession made Nevaeh blush ❤️ | **N3on surprised Nevaeh with a gift 💀** | `ok` |
| **8** | `3409-3429s` | N3on got the toilet tree, N3on got the hype 🔥 | N3on gifted Nevaeh, who was surprised 💀 | **N3on shared a joke with the girls 🔥** | `ok` |