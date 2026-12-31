"""Local AI voice caller agent.

    python main.py                 # voice mode (mic + speakers)
    python main.py --text          # type instead of speak
    python main.py --llm ollama    # fully offline brain
    python main.py --input-device 1 --output-device 3
    python main.py --auto          # no Enter key: a call starts when someone speaks on the line
    python main.py --list-devices
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

from loguru import logger

from app.config import get_settings
from app.knowledge_base import KnowledgeBase
from app.order_store import OrderStore
from app.ui import ConsoleUI


def parse_args() -> argparse.Namespace:
    """Read the command-line options (--text, --llm, --auto, ...) and return them."""
    ap = argparse.ArgumentParser(description="Local AI voice order-taking agent")
    ap.add_argument("--text", action="store_true", help="type instead of speaking")
    ap.add_argument("--llm", choices=["openai", "claude", "ollama"], help="override LLM_PROVIDER")
    ap.add_argument("--input-device", type=int, help="microphone device index")
    ap.add_argument("--output-device", type=int, help="speaker device index")
    ap.add_argument("--barge-in", action="store_true", help="let the caller interrupt (headphones only)")
    ap.add_argument("--list-devices", action="store_true", help="list audio devices and exit")
    ap.add_argument("--auto", action="store_true", help="voice mode: start a call when someone speaks, no Enter key")
    ap.add_argument("--once", action="store_true", help="handle a single call then exit")
    ap.add_argument("--debug", action="store_true", help="verbose logging to console")
    return ap.parse_args()


def setup_logging(logs_dir, debug: bool) -> None:
    """Send warnings (or everything with --debug) to the console and full logs to logs/app.log."""
    logger.remove()
    logger.add(sys.stderr, level="DEBUG" if debug else "WARNING")
    logs_dir.mkdir(parents=True, exist_ok=True)
    logger.add(logs_dir / "app.log", level="DEBUG", rotation="5 MB", retention=5, encoding="utf-8")


def preflight(settings, ui: ConsoleUI) -> bool:
    """Check the chosen AI brain works (API key valid, model exists, Ollama running) before taking calls.

    Returns True if everything is OK, False (after printing an error) if not.
    """
    if settings.llm_provider == "openai":
        if not settings.openai_api_key:
            ui.error("OPENAI_API_KEY is empty. Put it in .env.")
            return False
        import openai

        try:  # find a bad key or model name now, not in front of the first caller
            openai.OpenAI(api_key=settings.openai_api_key, timeout=10, max_retries=1).models.retrieve(
                settings.openai_model
            )
        except openai.AuthenticationError:
            ui.error("OpenAI rejected OPENAI_API_KEY. Check the key in .env.")
            return False
        except openai.NotFoundError:
            ui.error(f"OpenAI model '{settings.openai_model}' isn't available to this key. Check OPENAI_MODEL.")
            return False
        except openai.APIConnectionError as e:
            ui.error(f"Can't reach the OpenAI API ({e}). Check the internet connection.")
            return False
    if settings.llm_provider == "claude" and not settings.anthropic_api_key:
        import os

        if not os.environ.get("ANTHROPIC_AUTH_TOKEN"):
            ui.error("ANTHROPIC_API_KEY is empty. Put it in .env, or run with --llm ollama.")
            return False
    if settings.llm_provider == "claude":
        # Find a bad key or model name now, not in front of the first caller.
        import anthropic

        try:
            anthropic.Anthropic(api_key=settings.anthropic_api_key or None, timeout=10, max_retries=1).models.retrieve(
                settings.claude_model
            )
        except anthropic.AuthenticationError:
            ui.error("Claude rejected ANTHROPIC_API_KEY. Check the key in .env.")
            return False
        except anthropic.NotFoundError:
            ui.error(f"Claude model '{settings.claude_model}' isn't available to this key. Check CLAUDE_MODEL in .env.")
            return False
        except anthropic.APIConnectionError as e:
            ui.error(f"Can't reach the Claude API ({e}). Check the internet connection.")
            return False
    if settings.llm_provider == "ollama":
        try:
            import ollama

            names = {m.model for m in ollama.Client(host=settings.ollama_host).list().models}
            if not any(n == settings.ollama_model or n.startswith(settings.ollama_model + ":") for n in names):
                ui.error(f"Ollama model '{settings.ollama_model}' not found. Run: ollama pull {settings.ollama_model}")
                return False
        except Exception as e:
            ui.error(f"Can't reach Ollama at {settings.ollama_host} ({e}). Start it with: ollama serve")
            return False
    return True


def between_calls(settings, kb, store, ui: ConsoleUI) -> None:
    """Housekeeping so nothing is lost and the next call sees current data."""
    if kb.has_unsaved_changes:
        try:
            kb.save()
        except Exception as e:
            ui.warn(f"Stock not saved yet: {e}")
    try:
        if kb.reload_if_changed():
            ui.info("products.xlsx changed: catalog reloaded.")
    except Exception as e:  # e.g. a half-saved sheet: keep using the last good catalog
        ui.warn(f"Couldn't reload products.xlsx, keeping the current catalog: {e}")
    moved = store.flush_pending()
    if moved:
        ui.info(f"Moved {moved} pending row(s) into orders.xlsx.")
    cutoff = time.time() - settings.log_retention_days * 86400
    for path in settings.logs_dir.glob("call_*.json"):
        if path.stat().st_mtime < cutoff:
            path.unlink()


async def run(args: argparse.Namespace) -> int:
    """Main program loop: load settings, products and models, then handle calls one after another.

    Returns the exit code (0 = OK, 1 = error).
    """
    settings = get_settings()
    overrides = {}
    if args.llm:
        overrides["llm_provider"] = args.llm
    if args.input_device is not None:
        overrides["input_device"] = args.input_device
    if args.output_device is not None:
        overrides["output_device"] = args.output_device
    if args.barge_in:
        overrides["barge_in"] = True
    if overrides:
        settings = settings.model_copy(update=overrides)

    setup_logging(settings.logs_dir, args.debug)
    ui = ConsoleUI(settings.currency)

    if not settings.products_path.exists():
        from scripts.make_sample_products import write_products

        write_products(settings.products_path)
    kb = KnowledgeBase(settings.products_path)
    store = OrderStore(settings.orders_path, settings.pending_orders_path, settings.timezone)
    if store.excel_lock_file_present():
        ui.warn("orders.xlsx looks open in Excel. Close it, or orders will go to orders_pending.csv.")

    if not preflight(settings, ui):
        return 1

    from app.notifier import EmailNotifier
    from app.rag import open_index

    notifier = EmailNotifier(settings, store)
    kb_index = open_index(settings)
    if kb_index is None or len(kb_index) == 0:
        ui.warn("Knowledge base is empty: run `python scripts/ingest.py` so Sara can answer store questions.")
        kb_index = kb_index if kb_index is not None and len(kb_index) else None

    from app.call_session import CallSession, TextIO, VoiceIO, VoiceModels

    models = None
    if not args.text:
        with ui.console.status("Loading speech models (first run downloads Whisper)…"):
            try:
                models = VoiceModels.load(settings, kb.product_names())
            except FileNotFoundError as e:
                ui.error(str(e))
                return 1

    brain = {
        "openai": f"openai:{settings.openai_model}",
        "claude": settings.claude_model,
        "ollama": f"ollama:{settings.ollama_model}",
    }[settings.llm_provider]
    ui.banner(
        f"{settings.store_name} — AI phone agent",
        f"Mode: {'text' if args.text else 'voice'} | Brain: {brain} | Products: {len(kb)}"
        + (" | Barge-in ON" if settings.barge_in and not args.text else ""),
    )

    auto = args.auto and not args.text
    while True:
        between_calls(settings, kb, store, ui)
        if auto:
            ui.info("Waiting for a caller to speak… (Ctrl+C to quit)")
        else:
            try:
                await asyncio.to_thread(
                    ui.console.input, "\n[bold]Press Enter to start a call (Ctrl+C to quit)[/] "
                )
            except EOFError:
                return 0
        try:
            io = TextIO(ui) if args.text else VoiceIO(settings, ui, models)
            if auto:
                await io.wait_for_caller()
        except Exception as e:  # e.g. mic unplugged: report it and stay up for the next call
            logger.exception("Could not start the call")
            ui.error(f"Could not start the call: {e}")
            if args.once:
                return 1
            await asyncio.sleep(2)
            continue
        if args.text:
            ui.info("(Type your replies. Press Enter on an empty line to simulate silence.)")
        session = CallSession(settings, kb, store, io, ui, notifier=notifier, kb_index=kb_index)
        try:
            await session.run()
        except Exception as e:  # one bad call must not take the agent down
            logger.exception("Call crashed")
            ui.error(f"Call ended with an error: {e}")
        finally:
            await io.close()
        if args.once:
            return 0


def main() -> None:
    """Entry point: list audio devices if asked, otherwise start the agent until Ctrl+C."""
    args = parse_args()
    if args.list_devices:
        from app.audio_io import list_devices

        print(list_devices())
        return
    try:
        sys.exit(asyncio.run(run(args)))
    except KeyboardInterrupt:
        print("\nBye!")


if __name__ == "__main__":
    main()
