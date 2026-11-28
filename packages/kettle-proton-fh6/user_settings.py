# Kettle Proton FH6: environment Proton merges into the session (Proton only adds keys that
# are not already set, so anything the user exports wins).
#
# Gated on SteamGameId, so setting this tool as the default for every app changes nothing
# except Forza Horizon 4/5.  Kept out of the proton script on purpose: a Proton update
# rewrites that script, and this file survives it.
import os

# 1293830 = Forza Horizon 4, 1551360 = Forza Horizon 5
_FORZA = ("1293830", "1551360")

user_settings = {}

if os.environ.get("SteamGameId", "") in _FORZA:
    user_settings = {
        # Adreno 740 has sparse PRR through drm/msm VM_BIND, but Turnip only exposes
        # sparseResidencyImage2D when every UBWC format is compatible.  Without this,
        # vkd3d-proton falls back to eager committed allocations for Forza's ~7,300 BC
        # reserved textures (~10 GiB unevictable shmem, OOM kill).
        "FD_DEV_FEATURES": "ubwc_all_formats_compatible=1",
        # Turnip from packages/kettle-turnip rather than the loader's default build.
        "VK_DRIVER_FILES": "/usr/lib/kettle-turnip/share/vulkan/icd.d/freedreno_icd.aarch64.json",
        "VKD3D_CONFIG": "adreno_7xx_extra_compat,descriptor_heap_robustness,skip_null_sparse_tiles",
        # noubwc: Forza's tiled resources misrender with UBWC on this GPU.
        "TU_DEBUG": "startup,noubwc",
        "PROTON_LOG": "1",
    }
