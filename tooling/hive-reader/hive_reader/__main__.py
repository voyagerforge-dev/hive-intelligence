"""python -m hive_reader serve | fetch-models | check-models"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from . import models
from .settings import Settings

PORT = 5002


def _device() -> str:
    try:
        import pynvml

        pynvml.nvmlInit()
        name = pynvml.nvmlDeviceGetName(pynvml.nvmlDeviceGetHandleByIndex(0))
    except Exception:
        return "cpu"
    return f"cuda:0 {name.decode() if isinstance(name, bytes) else name}"


def serve(settings: Settings) -> int:
    import uvicorn

    from .app import Services, create_app
    from .clip import ClipClassifier
    from .docling import DoclingProxy
    from .embed import TextEmbedder
    from .gpu import CONFLICTS, Arbiter, nvml_free_mib
    from .layout import LayoutDetector
    from .pipeline import Reader
    from .verify import TextVerifier
    from .vlm import VlmServer

    gone = models.missing(
        settings.hub_cache,
        embed_model=settings.embed_model,
        verify_model=settings.verify_model,
    )
    if gone:
        print("Refusing to start: these pinned model files are not in the volume. Run "
              "`docker compose run --rm hive-reader fetch-models` first:", file=sys.stderr)
        print("\n".join(f"  {name}" for name in gone), file=sys.stderr)
        return 2
    device_info = _device()
    torch_device = "cuda" if device_info.startswith("cuda") else "cpu"
    clip = ClipClassifier(settings.hub_cache, settings.clip_need_mib)
    layout = LayoutDetector(settings.hub_cache, settings.layout_need_mib)
    vlm = VlmServer(settings.hub_cache, settings.vlm_need_mib, settings.vlm_start_need_mib,
                    settings.vlm_port,
                    settings.vlm_gpu_memory_utilization, settings.vlm_start_timeout_s)
    embed = TextEmbedder(
        settings.hub_cache,
        settings.embed_need_mib,
        model_id=settings.embed_model,
        device=torch_device,
    )
    verify = TextVerifier(
        settings.hub_cache,
        settings.verify_need_mib,
        model_id=settings.verify_model,
        device=torch_device,
    )
    arbiter = Arbiter(
        [clip, layout, vlm, embed, verify],
        conflicts=CONFLICTS,
        idle_s=settings.idle_unload_s,
        wait_s=settings.gpu_wait_s,
        free_mib=nvml_free_mib(),
    )
    services = Services(
        arbiter=arbiter,
        clip=clip,
        reader=Reader(arbiter, layout, vlm),
        docling=DoclingProxy(settings.docling_url),
        device=device_info,
        api_key=settings.api_key(),
        max_upload_bytes=settings.max_upload_bytes,
        embed=embed,
        verify=verify,
        on_start=[lambda: arbiter.warm("paddleocr_vl")],
        on_stop=[vlm.stop],
    )
    logging.getLogger("hive_reader").info(
        "X-Api-Key %s", "required" if services.api_key else "not required (no key file)")
    uvicorn.run(create_app(services), host="0.0.0.0", port=PORT, log_level="info")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hive_reader")
    parser.add_argument("command", choices=("serve", "fetch-models", "check-models"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = Settings.from_env()
    if args.command == "fetch-models":
        # The one command allowed to reach Hugging Face, and only for the pinned commits.
        os.environ["HF_HUB_OFFLINE"] = "0"
        models.fetch(settings.hub_cache)
        args.command = "check-models"
    if args.command == "check-models":
        gone = models.missing(
            settings.hub_cache,
            embed_model=settings.embed_model,
            verify_model=settings.verify_model,
        )
        for model in models.ALL:
            print(f"{model.version}: {model.snapshot(settings.hub_cache)}")
        if gone:
            print("missing:\n" + "\n".join(f"  {name}" for name in gone), file=sys.stderr)
            return 1
        return 0
    return serve(settings)


if __name__ == "__main__":
    raise SystemExit(main())
