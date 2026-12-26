/**
 * Foreman's panel drawn in OpenCode's terminal interface: a section in the sidebar, a word under the prompt, and the
 * panel beside the chat (a page of its own where no session is open). What is on it and what each key does is
 * `../shared/panel.ts`; this file only draws. OpenCode compiles it as it loads it: no build step. Loaded by `tui.ts`,
 * whose `/foreman` goes on answering in dialogs in an OpenCode where this file cannot load.
 */
import { createEffect, createSignal, For, on, onCleanup, Show } from "solid-js"
import { createPanel } from "../shared/panel.ts"
import type { Action, Host, Line, Tone } from "../shared/panel.ts"

const NAME = "foreman"
const SIDEBAR_ITEMS = 4
const WIDE = 100 // columns: the page outside a session is no wider

type Hosted = Pick<Host, "where" | "ask" | "choose" | "write" | "pickModel">
export type Mounted = { open: () => void; during: <T>(label: string, work: () => Promise<T>) => Promise<T | undefined>; refresh: () => void; stop: () => void }

export function mount(ctx: any, hosted: Hosted): Mounted {
  const [version, setVersion] = createSignal(0)
  let isFront = false
  let leave: (() => void) | undefined // how the panel on screen is closed
  const panel = createPanel({
    ...hosted,
    // a dialog of OpenCode's takes the keys without taking the panel's focus: it changes the mode
    isOpen: () => isOpen(),
    isFront: () => isFront && ctx.keymap.mode.current() === "base",
    close: () => leave?.(),
    notice: (message, isBad) => ctx.ui.toast.show({ title: "Foreman", message, variant: isBad ? "error" : "info" }),
    changed: () => setVersion((n) => n + 1),
  })
  const seen = <T,>(read: () => T) => () => (version(), read())
  const view = seen(panel.view)
  const color = (tone?: Tone) => {
    const text = ctx.theme.text
    return tone === "ok" ? text.feedback.success.base : tone === "warn" ? text.feedback.warning.base : tone === "bad" ? text.feedback.error.base
      : tone === "accent" ? text.action.primary.base : tone === "dim" ? text.muted : text.base
  }
  const Row = (props: { line: Line }) => (
    <text fg={color()} wrapMode="word">
      <For each={props.line}>{(s) => <span style={{ fg: color(s.tone), bold: s.bold === true }}>{s.text}</span>}</For>
    </text>
  )
  const Button = (props: { action: Action; isMain?: boolean }) => (
    <box flexShrink={0} onMouseUp={(e: any) => { e.stopPropagation(); props.action.run() }}>
      <text fg={props.isMain ? color("accent") : color("dim")} wrapMode="none">
        [ {props.action.key === "escape" ? "esc" : props.action.key}: {props.action.label} ]
      </text>
    </box>
  )
  const Buttons = (props: { actions: Action[]; isMain?: boolean }) => (
    <box flexDirection="row" flexWrap="wrap" columnGap={1}>
      <For each={props.actions}>{(a, i) => <Button action={a} isMain={props.isMain && i() === 0} />}</For>
    </box>
  )

  function Panel(props: { isFocused: () => boolean; onFocus: () => void; onClose: () => void }) {
    let scroll: any
    createEffect(() => { isFront = props.isFocused() })
    const mine = () => props.onClose()
    leave = mine
    onCleanup(() => {
      if (leave !== mine) return // another one was drawn first: a panel opened in another tab
      isFront = false
      leave = undefined
    })
    const key = (bind: string, title: string, run: () => void) => ({ bind, title, group: "Foreman", run })
    const step = (by: 1 | -1) => {
      if (!panel.move(by)) return scroll?.scrollBy(by)
      scroll?.scrollChildIntoView?.(`foreman-${view().selected}`)
    }
    ctx.keymap.layer(() => {
      const v = view()
      const own = v.blocks.find((b) => b.id !== undefined && b.id === v.selected)?.actions ?? []
      return {
        enabled: () => props.isFocused(),
        commands: [
          key("up", "Previous", () => step(-1)),
          key("down", "Next", () => step(1)),
          key("pageup", "Scroll up", () => scroll?.scrollBy(-10)),
          key("pagedown", "Scroll down", () => scroll?.scrollBy(10)),
          ...[...own, ...v.actions].map((a) => key(a.key, a.label, () => void panel.press(a.key))),
        ],
      }
    })
    return (
      <box flexGrow={1} flexDirection="column" paddingLeft={2} paddingRight={2} paddingTop={1} gap={1} backgroundColor={ctx.theme.background.raised.base} onMouseUp={() => props.onFocus()}>
        <box flexShrink={0}>
          <text fg={color("accent")}><b>{view().title}</b></text>
        </box>
        <scrollbox ref={(r: any) => (scroll = r)} flexGrow={1} minHeight={0} horizontalScrollbarOptions={{ visible: false }}>
          <For each={view().lines}>{(l) => <Row line={l} />}</For>
          <For each={view().blocks}>
            {(b) => (
              <box flexDirection="column" flexShrink={0} marginTop={b.heading || (b.id && !b.isPlain) ? 1 : 0}>
                <Show when={b.heading}>
                  <box flexDirection="row" justifyContent="space-between" border={["bottom"]} borderColor={ctx.theme.border.base}>
                    <text fg={color("dim")}><b>{b.heading?.title}</b></text>
                    <text fg={color("dim")}>{b.heading?.count ?? ""}</text>
                  </box>
                </Show>
                <Show when={b.id !== undefined && b.isPlain}>
                  <box id={`foreman-${b.id}`} flexDirection="column"
                    onMouseUp={() => { props.onFocus(); if (view().selected === b.id) b.actions[0]?.run(); else panel.select(b.id ?? "") }}>
                    <For each={b.lines}>{(l, i) => <Row line={i() === 0 ? [{ text: view().selected === b.id ? "› " : "  ", tone: "accent" }, ...l] : [{ text: "  " }, ...l]} />}</For>
                    <Show when={view().selected === b.id}><Buttons actions={b.actions} isMain /></Show>
                  </box>
                </Show>
                <Show when={b.id === undefined}><For each={b.lines}>{(l) => <Row line={l} />}</For></Show>
                <Show when={b.id !== undefined && !b.isPlain}>
                  <box id={`foreman-${b.id}`} flexDirection="column" border borderStyle="rounded" paddingLeft={1} paddingRight={1}
                    borderColor={view().selected === b.id ? color("accent") : ctx.theme.border.base}
                    onMouseUp={() => { props.onFocus(); panel.select(b.id ?? "") }}>
                    <For each={b.lines}>{(l) => <Row line={l} />}</For>
                    <Buttons actions={b.actions} isMain={view().selected === b.id} />
                  </box>
                </Show>
              </box>
            )}
          </For>
        </scrollbox>
        <box flexShrink={0} paddingBottom={1}>
          <Buttons actions={view().actions} />
        </box>
      </box>
    )
  }

  const session = (): string | undefined => {
    const route = ctx.ui.router.current()
    return route?.type === "session" ? route.sessionID : undefined
  }
  const isOpen = () => leave !== undefined || ctx.ui.panel.current()?.name === NAME
  function open() {
    panel.home()
    void panel.refresh(true)
    if (ctx.ui.panel.open(NAME)) return
    // no session, so no panel beside it: a page, which goes back where it was. A copy: the route is a live object
    const from = { ...ctx.ui.router.current() }
    if (from.type === "plugin" && from.name === NAME) return
    ctx.ui.router.navigate({ type: "plugin", name: NAME, data: { from } })
  }

  ctx.ui.slot({
    append: "session.panel",
    render: (p: any) => (
      <Show when={p.name === NAME}>
        <Panel isFocused={() => p.focused} onFocus={() => p.focus()} onClose={() => p.close()} />
      </Show>
    ),
  })
  ctx.ui.router.register({
    name: NAME,
    render: (p: any) => (
      <box flexDirection="column" flexGrow={1} maxWidth={WIDE}>
        <Panel isFocused={() => true} onFocus={() => {}} onClose={() => ctx.ui.router.navigate(p.data?.from ?? { type: "home" })} />
      </box>
    ),
  })
  ctx.ui.slot({
    append: "sidebar.content",
    render: () => (
      <box flexDirection="column" onMouseUp={open}>
        <box flexDirection="row" justifyContent="space-between">
          <text fg={color("accent")}><b>Foreman</b></text>
          <text fg={color("warn")}>{seen(panel.count)() ? `${seen(panel.count)()} waiting for you` : ""}</text>
        </box>
        <Row line={seen(panel.where)()} />
        <For each={seen(() => panel.brief(SIDEBAR_ITEMS))()}>{(l) => <Row line={l} />}</For>
        <text fg={color("dim")}>/foreman opens the panel</text>
      </box>
    ),
  })
  ctx.ui.slot({
    append: "prompt.footer.status",
    render: () => (
      <Show when={seen(panel.status)()}>
        <box flexShrink={0} onMouseUp={open}><text fg={color("accent")} wrapMode="none">{seen(panel.status)()}</text></box>
      </Show>
    ),
  })

  const look = () => {
    void panel.sync().then((more) => {
      if (more > 0) panel.arrived()
      if (more > 0 && !isOpen()) {
        ctx.ui.toast.show({ title: "Foreman", message: `${panel.count()} waiting for you. Open its panel with /foreman.`, variant: "info" })
      }
    }).catch(() => {})
  }
  // another session on screen (a tab, a new one): what waits, and its repository, are read for that one
  ctx.ui.slot({ append: "app", render: () => (createEffect(on(session, look)), null) })
  const offs = ["succeeded", "failed", "interrupted"].map((end) => ctx.data.on(`session.execution.${end}`, (e: any) => {
    if (e?.data?.sessionID === session()) look()
  }))
  const stop = () => {
    panel.stop()
    for (const off of offs) off()
  }
  return { open, during: panel.during, refresh: () => void panel.sync(true), stop }
}
