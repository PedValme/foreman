/**
 * Foreman's panel drawn in pi: `/foreman` opens it over the prompt, and while something waits a few lines stay above the
 * prompt and in the footer. What is on it and what each key does is `../shared/panel.ts`; this file only draws. Loaded
 * by `foreman.ts` in pi's terminal interface alone, because its one import is pi's own (pi gives it to every extension).
 */
import type { ExtensionContext, Theme } from "@earendil-works/pi-coding-agent";
import { parseKey, truncateToWidth, visibleWidth, wrapTextWithAnsi } from "@earendil-works/pi-tui";
import { createPanel, plain } from "../shared/panel.ts";
import type { Line, Panel, Tone, Where } from "../shared/panel.ts";

const KEY = "foreman";
const WIDGET_ITEMS = 4;
const AROUND = 12; // rows left to the chat, the footer and this panel's own frame
const COLOR = { accent: "accent", dim: "dim", ok: "success", warn: "warning", bad: "error" } as const satisfies Record<Tone, string>;
const NAMES: Record<string, string> = { escape: "esc", enter: "enter" };

type Asked = (request: Record<string, unknown>, cwd: string, limitMs: number) => Promise<unknown>;

const paint = (theme: Theme, line: Line): string =>
	line.map((s) => {
		const text = s.bold ? theme.bold(s.text) : s.text;
		return s.tone ? theme.fg(COLOR[s.tone], text) : text;
	}).join("");

const pad = (text: string, width: number) => text + " ".repeat(Math.max(0, width - visibleWidth(text)));

/** The panel's rows: a frame, the part that fits from row `scroll` (or, with none, around the selection), and the keys. */
export function draw(panel: Panel, theme: Theme, width: number, rows: number, scroll?: number): { lines: string[]; start: number; most: number } {
	const inner = Math.max(1, width - 4);
	const v = panel.view();
	const body = v.lines.flatMap((line) => wrapTextWithAnsi(paint(theme, line), inner));
	let from = 0;
	let to = 0;
	for (const block of v.blocks) {
		if (block.heading) {
			body.push("", pad(theme.fg("muted", theme.bold(block.heading.title)), inner - 4) + (block.heading.count === undefined ? "" : theme.fg("muted", String(block.heading.count))),
				theme.fg("borderMuted", "─".repeat(inner)));
		}
		const isChosen = block.id !== undefined && block.id === v.selected;
		if (isChosen) from = body.length;
		block.lines.forEach((line, i) => {
			const lead = block.id === undefined ? "" : isChosen && i === 0 ? theme.fg("accent", "› ") : "  ";
			for (const [n, text] of wrapTextWithAnsi(paint(theme, line), Math.max(1, inner - visibleWidth(lead))).entries()) {
				const row = (n === 0 ? lead : block.id === undefined ? "" : "  ") + text;
				body.push(isChosen ? theme.bg("selectedBg", pad(row, inner)) : row);
			}
		});
		if (isChosen) to = body.length;
	}
	const own = v.blocks.find((b) => b.id !== undefined && b.id === v.selected)?.actions ?? [];
	const hints = [...(v.selected === undefined ? [] : [{ key: "↑↓", label: "choose" }]), { key: "pgup/pgdn", label: "scroll" }, ...own, ...v.actions];
	const written = (all: typeof hints) =>
		wrapTextWithAnsi(all.map((a) => `${theme.fg("accent", theme.bold(NAMES[a.key] ?? a.key))}${theme.fg("dim", `\u00a0${a.label.replace(/ /g, "\u00a0")}`)}`).join("  "), inner);
	let keys = written(hints);
	const room = Math.max(3, rows - AROUND - keys.length);
	const most = Math.max(0, body.length - room);
	if (most === 0) keys = written(hints.filter((a) => a.key !== "pgup/pgdn")); // it all fits
	const start = Math.max(0, Math.min(most, scroll ?? (to > room ? Math.min(from, to - room) : 0)));
	const shown = body.slice(start, start + room);
	const cut = [start > 0 ? "↑" : "", start < most ? "↓" : ""].join("");
	const edge = (text: string) => theme.fg("accent", text);
	const row = (text: string) => `${edge("│")} ${pad(truncateToWidth(text, inner, "…"), inner)} ${edge("│")}`;
	const title = truncateToWidth(` ${plain(v.title)} `, Math.max(1, width - 6), "…");
	const foot = cut ? ` ${cut} ` : "";
	return {
		start,
		most,
		lines: [
			edge("╭─") + theme.fg("accent", theme.bold(title)) + edge(`${"─".repeat(Math.max(0, width - 3 - visibleWidth(title)))}╮`),
			...shown.map(row), row(""), ...keys.map(row),
			edge(`╰${"─".repeat(Math.max(0, width - 2 - visibleWidth(foot)))}`) + theme.fg("dim", foot) + edge("╯"),
		].map((l) => truncateToWidth(l, width, "")),
	};
}

const LIST = 10; // what pi's selector shows without scrolling
const EFFORTS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]; // pi.py: EFFORTS

/** The models pi has a login for (the person's own short list, when they keep one), then the thinking level. pi's selector
 * has no search: with many models, the provider is asked first. */
async function pickModel(ctx: ExtensionContext): Promise<string | undefined> {
	const scoped = ctx.scopedModels ?? [];
	const models = scoped.length ? scoped.map((s) => s.model) : ctx.modelRegistry.getAvailable();
	const names = [...new Set(models.map((m) => `${m.provider}/${m.id}`))].filter((n) => !/\s/.test(n)).sort();
	if (!names.length) return "";
	const providers = [...new Set(models.map((m) => m.provider))].sort();
	const provider = names.length > LIST && providers.length > 1 ? await ctx.ui.select("Reviewer: whose model", providers) : "";
	if (provider === undefined) return undefined;
	const model = await ctx.ui.select("Reviewer: which model", names.filter((n) => !provider || n.startsWith(`${provider}/`)));
	if (model === undefined) return undefined;
	const usual = "pi's default for it";
	const effort = await ctx.ui.select(`${model}: thinking level`, [usual, ...EFFORTS]);
	return effort === undefined ? undefined : effort === usual ? model : `${model} ${effort}`;
}

export type PiPanel = Panel & {
	open: (ctx: ExtensionContext) => Promise<void>;
	use: (ctx: ExtensionContext) => void;
	/** Runs what opens one of pi's dialogs: until it closes, the panel opens none over it. */
	covered: <T>(open: () => Promise<T>) => Promise<T>;
};

/** One panel per session of pi: pi starts a fresh copy of the extension for each. */
export function mount(first: ExtensionContext, ask: Asked, where: (ctx: ExtensionContext) => Where): PiPanel {
	let ctx = first; // the latest one pi gave: its model and thinking level are the session's of now
	let redraw: (() => void) | undefined;
	let close: (() => void) | undefined;
	let covers = 0; // how many of pi's dialogs are open over the panel
	let drawn = "";
	const covered = async <T>(open: () => Promise<T>): Promise<T> => {
		covers++;
		try {
			return await open();
		} finally {
			covers--;
		}
	};

	/** The lines above the prompt and the footer's: written only when they change. */
	const always = () => {
		const status = panel.status();
		const items = close === undefined ? panel.brief(WIDGET_ITEMS) : [];
		const now = JSON.stringify([status, items, items.length ? panel.where() : []]);
		if (now === drawn) return;
		drawn = now;
		ctx.ui.setStatus(KEY, status || undefined);
		if (!items.length) {
			ctx.ui.setWidget(KEY, undefined);
			return;
		}
		const lines: Line[] = [[{ text: "Foreman  ", tone: "accent", bold: true }, ...panel.where()], ...items, [{ text: "/foreman to decide", tone: "dim" }]];
		ctx.ui.setWidget(KEY, (_tui, theme) => ({
			render: (width: number) => lines.map((l) => truncateToWidth(` ${paint(theme, l)}`, width, "…")),
			invalidate() {},
		}));
	};

	const panel = createPanel({
		where: () => where(ctx),
		ask: (request, limitMs) => ask(request, ctx.cwd, limitMs),
		choose: (title, options) => covered(async () => {
			const picked = await ctx.ui.select(title, options.map((o) => o.label));
			return options.find((o) => o.label === picked)?.value ?? null;
		}),
		write: (title, value) => covered(() => ctx.ui.editor(title, value)),
		pickModel: () => covered(() => pickModel(ctx)),
		isOpen: () => close !== undefined,
		isFront: () => close !== undefined && covers === 0,
		close: () => close?.(),
		notice: (text, isBad) => ctx.ui.notify(text, isBad ? "error" : "info"),
		changed: () => {
			try {
				always();
				redraw?.();
			} catch {} // pi has left this session: nothing to draw on
		},
	});

	return {
		...panel,
		covered,
		use: (now) => {
			ctx = now;
		},
		open: async (now) => {
			ctx = now;
			if (close !== undefined) return;
			panel.home();
			let scroll: number | undefined = 0; // undefined: it follows the selection
			void panel.refresh(true);
			await ctx.ui.custom<void>((tui, theme, _keys, done) => {
				let last = { start: 0, most: 0 };
				close = () => done();
				redraw = () => tui.requestRender();
				always();
				return {
					render: (width: number) => {
						const out = draw(panel, theme, width, tui.terminal.rows, scroll);
						last = out;
						return out.lines;
					},
					invalidate() {},
					handleInput: (data: string) => {
						const key = parseKey(data);
						if (key === "ctrl+c") return done();
						const by = key === "up" || key === "k" ? -1 : key === "down" || key === "j" ? 1 : 0;
						const page = String(key).toLowerCase() === "pageup" ? -10 : String(key).toLowerCase() === "pagedown" ? 10 : 0;
						if (by !== 0 && panel.move(by)) {
							scroll = undefined;
							return tui.requestRender();
						}
						if (by !== 0 || page !== 0) {
							scroll = Math.max(0, Math.min(last.most, last.start + by + page));
							return tui.requestRender();
						}
						if (key !== undefined && panel.press(key === "return" ? "enter" : key)) scroll = 0;
					},
				};
			});
			close = undefined;
			redraw = undefined;
			always();
		},
	};
}
