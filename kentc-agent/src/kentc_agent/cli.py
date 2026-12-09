"""kentc-agent: v1-style compaction with consolidated local topic files.

    kentc-agent                                      chat in the current directory
    kentc-agent --workspace ~/cases/review             use an explicit workspace
    kentc-agent -w ~/cases/review "inspect the evidence folder"
    kentc-agent --persona personas/assistant.md --continue
    kentc-agent --info
"""

from __future__ import annotations

import argparse
import getpass
import sys
import warnings
from pathlib import Path

from .adapters.documents import attach_document
from .adapters.llm import LLMError, create_llm
from .adapters.session import Session
from .adapters.tools import CORE_TOOLS, ToolContext, ToolError, resolve
from .adapters.web_research import web_search_tool
from .agent import Aborted, Agent, build_tools, new_session_path
from .config import STATE_DIR, load_settings
from .context.compaction import CompactionError
from .ports import Events
from .ui import ConsoleUI, fmt_tokens

CHAT_HELP = """Commands:
  /attach <file> [question]  add a file to your next message (PDFs/images/large documents via the parsing sub-agent)
  /compact [focus]           compress old context into a checkpoint and local topic files
  /require <text>            pin an exact requirement for this session (kept verbatim across compaction/resume)
  /requirements              list the active pins
  /unrequire <number>        remove a pin
  /tokens                    context usage
  /new                       start a new session
  /tools                     list tools
  /quit                      exit (Ctrl-D)
Ctrl-C stops the current run; the conversation stays usable."""


# ---------------------------------------------------------------------- arguments
def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="kentc-agent", description="Agent with file-backed topic compaction.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("prompt", nargs="*", help="run this one prompt and print the answer ('-' reads stdin); "
                                              "without it: interactive chat")
    ap.add_argument("-w", "--workspace", default=".", help="workspace folder (default: current directory)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--acp", action="store_true", help="serve Agent Client Protocol over stdio")
    mode.add_argument("--login-chatgpt", action="store_true", help="sign in for ChatGPT subscription access")

    g = ap.add_argument_group("model")
    g.add_argument("--provider", choices=["openai", "qwen38", "openrouter", "chatgpt"],
                   help="LLM transport (default: openai)")
    g.add_argument("--prompt-api-key", action="store_true", help="prompt for the LLM API key without echoing it")
    g.add_argument("--qwen-backend", choices=["coordinator", "litellm"],
                   help="preferred Qwen backend (default: coordinator; automatic fallback before streamed output)")
    g.add_argument("--qwen-context-window", type=int, help="verified context limit safe for both Qwen backends")
    g.add_argument("--qwen-vision", action=argparse.BooleanOptionalAction, default=None,
                   help="explicitly enable or disable Qwen image input (default: disabled)")
    g.add_argument("--verify-tls", action=argparse.BooleanOptionalAction, default=None,
                   help="verify server TLS certificates (default: enabled)")
    g.add_argument("--trust-env", action=argparse.BooleanOptionalAction, default=None,
                   help="honor environment proxy settings (default: enabled)")
    g.add_argument("--base-url", help="OpenAI-compatible LLM server URL: Strata, a LiteLLM proxy, vLLM "
                                      "(default http://127.0.0.1:8081/v1, a local Strata)")
    g.add_argument("--model", help="model id (default: the server's)")
    g.add_argument("--effort", choices=["none", "low", "medium", "high"], help="reasoning effort")
    g.add_argument("--max-turns", type=int, help="model calls per prompt (or per workflow step) before stopping; "
                   "0 = no limit")
    g.add_argument("--tokens-per-minute", type=int,
                   help="shared rolling token quota for all agents (default: 0, admission disabled)")
    g.add_argument("--rate-limit-max-wait", type=float,
                   help="maximum total rate-limit waiting seconds per call (default: 120)")
    g.add_argument("--quiet", action="store_true", help="hide the model's reasoning")

    g = ap.add_argument_group("chat / prompt")
    g.add_argument("--tools", help="comma-separated tool allowlist (default: all)")
    g.add_argument("-c", "--continue", dest="cont", action="store_true", help="continue the latest session")
    g.add_argument("--session", help="session file to continue or create")
    g.add_argument("--no-session", action="store_true",
                   help="do not save the conversation journal; compression still writes topic files")
    g.add_argument("--requirement", action="append", default=[], metavar="TEXT",
                   help="pin an exact chat requirement across compaction and resume; repeatable")
    g.add_argument("-a", "--attach", action="append", default=[], help="file to add to the first message")
    g.add_argument("-s", "--instructions", help="extra system instructions (text or @file)")
    g.add_argument("--persona", help="persona file kept in the main agent's protected system context")
    g.add_argument("--info", action="store_true", help="show the model, context window and settings")
    return ap


# ---------------------------------------------------------------------- setup
def workspace(args: argparse.Namespace) -> Path:
    ws = Path(args.workspace).expanduser().resolve()
    if not ws.is_dir():
        raise SystemExit(f"workspace {ws} does not exist")
    return ws


def _read_api_key() -> str:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("LLM API key: ").strip()
    except (EOFError, getpass.GetPassWarning):
        raise ValueError("--prompt-api-key requires a terminal with echo control") from None
    except KeyboardInterrupt:
        raise Aborted from None
    if not key:
        raise ValueError("LLM API key cannot be empty")
    return key


def make_context(args: argparse.Namespace, ui: Events) -> ToolContext:
    ws = workspace(args)
    if args.provider == "chatgpt" and getattr(args, "prompt_api_key", False):
        raise ValueError("ChatGPT uses OAuth, not an API key; run kentc-agent --login-chatgpt")
    settings = load_settings(ws, {"base_url": args.base_url, "model": args.model,
                                  "provider": args.provider, "qwen_backend": args.qwen_backend,
                                  "qwen_context_window": args.qwen_context_window, "qwen_vision": args.qwen_vision,
                                  "verify_tls": args.verify_tls, "trust_env": args.trust_env,
                                  "reasoning_effort": args.effort,
                                  "api_key": _read_api_key() if args.prompt_api_key else None,
                                  "tokens_per_minute": args.tokens_per_minute,
                                  "rate_limit_max_wait": args.rate_limit_max_wait,
                                  "max_turns": args.max_turns, "show_reasoning": False if args.quiet else None,
                                  "persona_path": args.persona})
    if isinstance(ui, ConsoleUI):
        ui.show_reasoning = settings.show_reasoning
    return ToolContext(ws, settings, create_llm(settings), ui)


def open_session(args: argparse.Namespace, ws: Path) -> Session:
    if args.no_session:
        return Session()
    if args.session:
        p = Path(args.session).expanduser()
        p = p if p.is_absolute() else ws / p
        return Session.load(p) if p.is_file() else Session(p)
    if args.cont:
        found = sorted((ws / STATE_DIR / "sessions").glob("*.jsonl"))
        if found:
            return Session.load(found[-1])
    return Session(new_session_path(ws))


def make_agent(args: argparse.Namespace, ctx: ToolContext, session: Session, *,
               agent_class: type[Agent] = Agent) -> Agent:
    """The chat / one-shot agent: the core tools plus screened web_search, since a human is in the loop here.
    Workflow steps and studio agents get only the core tools (web through `web:` steps)."""
    instructions = args.instructions
    if instructions and instructions.startswith("@"):
        instructions = resolve(ctx, instructions[1:]).read_text(encoding="utf-8")
    tools = [t.strip() for t in args.tools.split(",") if t.strip()] if args.tools else None
    return agent_class(ctx, tools=build_tools(tools, {**CORE_TOOLS, "web_search": web_search_tool()}), session=session,
                       instructions=instructions)


def attachment(ctx: ToolContext, path: str, question: str | None = None) -> str:
    """A file for the next message: text as is; documents through the same policy as the read tool."""
    return attach_document(ctx, resolve(ctx, path), question, label=path)


# ---------------------------------------------------------------------- modes
def run_prompt(args: argparse.Namespace) -> int:
    ui = ConsoleUI(stream_content=sys.stdout.isatty())
    ctx = make_context(args, ui)
    prompt = sys.stdin.read() if args.prompt == ["-"] else " ".join(args.prompt)
    with make_agent(args, ctx, open_session(args, ctx.workspace)) as agent:
        for requirement in args.requirement:
            agent.session.set_requirement(requirement)
        answer = agent.run("\n\n".join([*(attachment(ctx, a) for a in args.attach), prompt]))
    ui.finish()
    if not ui.stream_content:
        print(answer)
    ui.status("main", ui.meter())
    return 0


def run_chat(args: argparse.Namespace) -> int:
    try:
        import readline
    except ImportError:          # Windows
        readline = None
    ui = ConsoleUI()
    ctx = make_context(args, ui)
    info = ctx.llm.info()
    session = open_session(args, ctx.workspace)
    agent = make_agent(args, ctx, session)
    for requirement in args.requirement:
        session.set_requirement(requirement)
    history = ctx.state_dir / "history"
    if readline is not None:
        history.parent.mkdir(parents=True, exist_ok=True)
        try:
            readline.read_history_file(history)
        except OSError:
            pass
    pending = [attachment(ctx, a) for a in args.attach]
    print(f"kentc-agent · {info.id} · {fmt_tokens(info.context_window)} context · workspace {ctx.workspace}")
    if session.path:
        print(f"session {session.path}" + (f" (resumed, {len(session.messages)} messages)" if session.messages else ""))
    print("/help for commands, Ctrl-D to exit")
    while True:
        try:
            line = input("\n› ").strip()
        except EOFError:
            print()
            break
        except KeyboardInterrupt:
            print()
            continue
        if readline is not None:
            readline.write_history_file(history)
        if not line:
            continue
        try:
            if line.startswith("/"):
                cmd, _, rest = line.partition(" ")
                if cmd in ("/quit", "/exit"):
                    break
                elif cmd == "/help":
                    print(CHAT_HELP)
                elif cmd == "/tokens":
                    print(f"context {fmt_tokens(agent.context_tokens())}/{fmt_tokens(agent.window)}; compact above "
                          f"{fmt_tokens(agent.window - agent.reserve)}; {len(session.messages)} messages")
                elif cmd == "/compact":
                    if not agent.compact(rest.strip() or None, force=True):
                        print("nothing to compact")
                elif cmd == "/require":
                    session.set_requirement(rest.strip())
                    print("requirement pinned")
                elif cmd == "/requirements":
                    print("\n".join(f"{i}. {text}" for i, text in enumerate(session.requirements, 1))
                          or "no active requirements")
                elif cmd == "/unrequire":
                    number = int(rest) if rest.strip().isdigit() else 0
                    if not 1 <= number <= len(session.requirements):
                        raise ValueError("use a pin number from /requirements")
                    session.set_requirement(session.requirements[number - 1], active=False)
                    print("requirement unpinned")
                elif cmd == "/new":
                    agent.close()
                    session = Session(None if args.no_session else new_session_path(ctx.workspace))
                    agent = make_agent(args, ctx, session)
                    print("new session" + (f": {session.path}" if session.path else ""))
                elif cmd == "/tools":
                    print("\n".join(f"{t.name}: {t.description}" for t in agent.tools.values()))
                elif cmd == "/attach":
                    path, _, question = rest.strip().partition(" ")
                    if not path:
                        print("usage: /attach <file> [question]")
                        continue
                    pending.append(attachment(ctx, path, question or None))
                    print(f"attached {path}; it goes with your next message")
                else:
                    print(f"unknown command {cmd}; /help")
                continue
            prompt = "\n\n".join([*pending, line])
            pending = []
            agent.run(prompt)
            ui.finish()
            ui.status("main", ui.meter())
        except Aborted:
            ui.finish()
            print("\n[stopped]")
        except (LLMError, ToolError, CompactionError, OSError, ValueError) as e:
            ui.finish()
            print(f"\nerror: {e}", file=sys.stderr)
    agent.close()
    return 0


def show_info(args: argparse.Namespace) -> int:
    ctx = make_context(args, ConsoleUI())
    info, s = ctx.llm.info(), ctx.settings
    print(f"server          {ctx.llm.base}")
    print(f"model           {info.id}  (images: {'yes' if info.vision else 'no'})")
    from .context.token_budget import compute_token_budget
    compact_at = info.context_window - compute_token_budget(info.context_window, s).reserve_tokens
    print(f"context window  {info.context_window}  (compact above {compact_at})")
    print(f"workspace       {ctx.workspace}")
    print(f"tools           {', '.join(t.name for t in build_tools(None))}")
    for k, v in vars(s).items():
        if k not in ("base_url", "api_key"):
            print(f"  {k:28} {v}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.login_chatgpt:
            from .adapters.codex import login_chatgpt
            login_chatgpt()
            return 0
        if args.acp:
            if args.prompt or args.info:
                raise ValueError("--acp serves chat sessions and cannot be combined with other command modes")
            from .acp import serve
            return serve(args)
        if args.info:
            return show_info(args)
        if args.prompt:
            return run_prompt(args)
        return run_chat(args)
    except Aborted:
        print("\n[stopped]", file=sys.stderr)
        return 130
    except (LLMError, ToolError, CompactionError, ValueError) as e:
        print(f"\nerror: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
