"""Foreman, a Hermes Agent plugin: a green check the agent did not rig.

Registers two hooks (``pre_tool_call``, ``pre_verify``), one slash command (``/foreman``) and two tools
(``foreman_check``, ``foreman_review``). The detector lives in ``foreman/detector.py`` and also runs on its own in
CI. ``/foreman review`` asks a second model through ``ctx.llm`` (``foreman/review.py``); with ``auto_review`` set to
``finish`` the agent's ``foreman_review`` tool runs it inside the turn (``foreman/finish.py``). ``/foreman merge`` only
shows the review that is stored: it never waits for a model. The board, merge and reject live in ``foreman/board.py``; the state of
each change, from the gate to the merge, in ``foreman/pipeline.py``.
"""
from .foreman import act, board, commands, finish, gate, read, review, where


def register(ctx):
    board.bind(ctx)   # ask_choice and dispatch_tool, from /foreman use, merge and reject only
    gate.bind(ctx)    # ctx.session_cwd(), to find the session's repository
    review.bind(ctx)  # ctx.llm: /foreman review, "Review first" and foreman_review (auto_review: finish)
    review.register_task(ctx)  # "Foreman review" in Hermes's auxiliary-model pickers; default: the first fallback
    ctx.register_hook("pre_tool_call", gate.on_pre_tool_call)
    ctx.register_hook("pre_verify", gate.on_pre_verify)
    ctx.register_command(
        "foreman",
        commands.handle_slash,
        description="Foreman: the board, the pipeline, verdicts, review, merge and reject with reasons (board, use, "
                    "prs, issues, pipeline, verdict, review, merge, reject, status, allow, notify, result, help)",
        args_hint="[board|use|prs|issues|pipeline|verdict|review|merge|reject|status|allow|notify|result|help]",
    )
    if callable(getattr(ctx, "register_rpc", None)):  # Hermes 0.23.3: Desktop's strip and pane
        ctx.register_rpc("where", where.rpc)  # what they ask, read-only
        ctx.register_rpc("read", read.rpc)    # the repositories, a repository, a change, what waits: read-only
        ctx.register_rpc("act", act.rpc)      # what their buttons do: the commands' own work, for the person's window
    ctx.register_tool(
        name="foreman_check",
        toolset="foreman",
        schema=commands.TOOL_SCHEMA,
        handler=commands.foreman_check_tool,
        description="Foreman's verdict for a git repository",
        emoji="",
    )
    ctx.register_tool(
        name="foreman_review",
        toolset="foreman",
        schema=finish.TOOL_SCHEMA,
        handler=finish.foreman_review_tool,
        description="Foreman's second-model review of the current change (advisory)",
        emoji="",
    )
