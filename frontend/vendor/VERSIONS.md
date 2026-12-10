# Vendored files

Third-party files served from our own server (CSP `'self'`, works offline). Downloaded once from jsdelivr;
each file's sha256 was checked against jsdelivr's package listing, and the three.js modules also against the
sha384 SRI values the viewer used before. `backend/tests/test_vendor.py` checks every row below.

Paths are relative to `frontend/`. To update: download the new pinned version, replace the files, update this table.

| Package | Version | Licence |
|---|---|---|
| three.js | 0.187.0 | MIT (`vendor/three/LICENSE`) |
| GSAP (core + CSSPlugin, ESM) | 3.13.0 | GreenSock Standard "no charge" licence, https://gsap.com/standard-license (see `vendor/gsap/README.md`); free for commercial use, all plugins included since 3.13 |
| Space Grotesk (variable, latin) | @fontsource-variable/space-grotesk 5.3.0 | SIL OFL 1.1 (`fonts/LICENSE-space-grotesk.txt`) |
| JetBrains Mono (variable, latin) | @fontsource-variable/jetbrains-mono 5.3.0 | SIL OFL 1.1 (`fonts/LICENSE-jetbrains-mono.txt`) |

## Files

| File | sha256 | Bytes | Source |
|---|---|---|---|
| `vendor/three/build/three.module.js` | `104f56145899722094556490d787aae0617cc2fc3382f31df02d724ea1aee341` | 658900 | https://cdn.jsdelivr.net/npm/three@0.187.0/build/three.module.js |
| `vendor/three/build/three.core.js` | `613e370f76638fdef83926642bf256dc9615684922de1ce1f63a8583e5d78578` | 1474799 | https://cdn.jsdelivr.net/npm/three@0.187.0/build/three.core.js |
| `vendor/three/examples/jsm/controls/OrbitControls.js` | `e7fca2fe9e7670a828af9b28084669a5909445b7f36f1f26cee9bf8f2961c32c` | 40918 | https://cdn.jsdelivr.net/npm/three@0.187.0/examples/jsm/controls/OrbitControls.js |
| `vendor/three/examples/jsm/loaders/GLTFLoader.js` | `532ac726e120039acbcd6cf54328c57acbf7b438176afaa6951257126d11bff1` | 119861 | https://cdn.jsdelivr.net/npm/three@0.187.0/examples/jsm/loaders/GLTFLoader.js |
| `vendor/three/examples/jsm/renderers/CSS2DRenderer.js` | `256abfc6ae1aa20eb83c10d7a0e26534527df65872e4d52da6354bee78288c34` | 7990 | https://cdn.jsdelivr.net/npm/three@0.187.0/examples/jsm/renderers/CSS2DRenderer.js |
| `vendor/three/examples/jsm/utils/BufferGeometryUtils.js` | `7bda2a8ba836b2bcf67cb938d4b9e1bb5d1b1bc616817103ed858c0b58296ce7` | 39153 | https://cdn.jsdelivr.net/npm/three@0.187.0/examples/jsm/utils/BufferGeometryUtils.js |
| `vendor/three/examples/jsm/utils/SkeletonUtils.js` | `b1632a703206c3d830de9fcbe515696770d04b71a15ee6b50afa6d2c3298c86f` | 11535 | https://cdn.jsdelivr.net/npm/three@0.187.0/examples/jsm/utils/SkeletonUtils.js |
| `vendor/three/LICENSE` | `8b378ebe60e2fe500158cb0ac71cb5e8b7d92953c2abcc63a0eb90499653b5bc` | 1081 | https://cdn.jsdelivr.net/npm/three@0.187.0/LICENSE |
| `vendor/gsap/index.js` | `070038235ba75ec2186d054ebd83ae94e6de6a971f5d3f3d6cd1037551f94faa` | 664 | https://cdn.jsdelivr.net/npm/gsap@3.13.0/index.js |
| `vendor/gsap/gsap-core.js` | `ffb65f1764ff3eaa636a35fa51f68bb5e29798ec4e3739ca997fab8bea81f762` | 171988 | https://cdn.jsdelivr.net/npm/gsap@3.13.0/gsap-core.js |
| `vendor/gsap/CSSPlugin.js` | `4a7b9a200dbcaaff43c3c565ad0aa0b25ac1980505c7cb72ff99c9cedf97feb4` | 63989 | https://cdn.jsdelivr.net/npm/gsap@3.13.0/CSSPlugin.js |
| `vendor/gsap/README.md` | `7675b3310fbe9bbed4d904d9f9afc617ae923f0463b30e4a47ae37c6bf9abb93` | 6194 | https://cdn.jsdelivr.net/npm/gsap@3.13.0/README.md |
| `fonts/space-grotesk-latin-wght-normal.woff2` | `0640890476fc1198ab4de571fb658de443c4d85b66466ec09534a8737ab1ce9d` | 22288 | https://cdn.jsdelivr.net/npm/@fontsource-variable/space-grotesk@5.3.0/files/space-grotesk-latin-wght-normal.woff2 |
| `fonts/LICENSE-space-grotesk.txt` | `18a4de52385f6b988782639d5d0cc1326e5a8c2de9a7f01d7b20d9aedcc60943` | 4401 | https://cdn.jsdelivr.net/npm/@fontsource-variable/space-grotesk@5.3.0/LICENSE |
| `fonts/jetbrains-mono-latin-wght-normal.woff2` | `18be452724bfdc236c074ca94a249a7f41a86752c7d04ab258ce9ed5651f6a7e` | 40404 | https://cdn.jsdelivr.net/npm/@fontsource-variable/jetbrains-mono@5.3.0/files/jetbrains-mono-latin-wght-normal.woff2 |
| `fonts/LICENSE-jetbrains-mono.txt` | `403581b69dac5cff4079205e01c6b467e56af449ecbd7247693ddb1baafa005b` | 4524 | https://cdn.jsdelivr.net/npm/@fontsource-variable/jetbrains-mono@5.3.0/LICENSE |
