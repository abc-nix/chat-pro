/*
 * chat-pro - frontend half of the message-row controls and the Branches
 * sidebar tab.
 *
 *   fork  (leftmost button)  -> a new chat, a full copy up to that message
 *   branch (rightmost)       -> `>` starts a variant inside this chat, `< n/m >`
 *                               walks the siblings of a message
 *
 * both are backend jobs (they write a chat / a tree file), so this store asks
 * the module's routes and then lets the core switch chats and re-render.
 *
 * one subtlety worth knowing: the ids of the branch nodes cannot be read off
 * the client's turn objects. core's turn_hash() deliberately ignores _metadata,
 * and mergeTurnHistory() reuses a turn whose hash matches - so an id added to a
 * message later would never reach the turn object already in memory. the state
 * route therefore maps *live message index* -> node id (`index_ids`), and that
 * is what the counters look up.
 *
 * WHERE THE CODE LIVES (core appends every file in webui/assets/js, alphabetically;
 * 'chat_pro.js' sorts first because '.' < '_', and each part registers itself below,
 * so the order among parts is irrelevant):
 *   chat_pro.js          the object, its state fields, the alpine bootstrap (this)
 *   chat_pro_branch.js   counters, > / < n/m > navigation, prune, fork modal
 *   chat_pro_graph.js    the branch graph window, its rail and hover miniature
 */

/* the module's folder name keys both this file's /ext-assets URL and the
 * /api/ext route prefix (server.py resolves both through the same module
 * registry), and that name is not the same in every checkout - chat-pro here,
 * chat_pro elsewhere. Read it off this file's own script tag instead of
 * hardcoding it; the literal below is only the fallback. */
const CP_MODULE = (() => {
    const tag = [...document.scripts].find(
        (script) => /\/ext-assets\/[^/]+\/js\/chat_pro\.js/.test(script.src || ""));
    return (tag && tag.src.match(/\/ext-assets\/([^/]+)\//) || [])[1] || "chat-pro";
})();

const CHAT_PRO = {};

// every part calls this at parse time; all of them run before alpine:init fires
function chatPart(part) {
    Object.assign(CHAT_PRO, part);
}

chatPart({
    forking: false,
    busy: false,

    hasTree: false,
    variants: {},
    indexIds: {},
    // live message index -> ABSOLUTE turn index, straight from the state route.
    // core only keeps a window of turns in memory now, so a card whose message
    // is older than that window has no turn index the client could derive.
    turnIndex: {},
    turnTotal: 0,
    branches: [],
    branchCount: 0,
    branchPoints: 0,
    active: [],
    // prompt node -> the message its branch goes on to, for the groups whose
    // counter was re-hung onto the answer (ChatTree._rehang_prompt_forks)
    continuations: {},
    chatId: null,

    _signature: null,
    _branchEdit: null,
    _patched: false,

    // node id awaiting the in-panel delete confirmation (see prune())
    confirming: null,

    // pending fork, answered by the modal in chat-pro/modals/chatpro_fork.html.
    // same reason libreta draws its own prompts: native confirm() is auto-answered
    // in some environments, so it forked without ever asking.
    forkConfirm: null,

    // the branch graph (modals/chatpro_graph.html): every node of the tree,
    // fetched only while that window is open. `state` stays the collapsed map
    // the poll refreshes; this is the heavy, on-demand payload.
    graphOpen: false,
    graphLoading: false,
    graphNodes: [],
    graphActive: [],
    graphStats: { nodes: 0, branches: 0 },

    // the graph's landmark rail: fork points and compression summaries, in canvas
    // order, so a long tree can be navigated without hunting for the one card.
    // built by _graphRailItems() from the payload (children / compressed), section
    // state remembered per browser.
    graphRail: { branches: [], compressions: [] },
    graphRailOpen: { branches: true, compressions: true },
});

chatPart({
    /* ----------------
     * bootstrapping
     * ----------------- */
    patch() {
        if (this._patched) { return true; }
        if (typeof window === "undefined" || !window.Alpine) { return false; }

        const alpine = window.Alpine;
        const chat = alpine.store("chat");

        // the chat store is registered by init.js inside its own alpine:init
        // listener, which runs *after* this module's - so this may be called
        // again later (alpine:initialized and the poll both retry)
        if (!chat || typeof chat.saveEdit !== "function") { return false; }

        const originalSave = chat.saveEdit.bind(chat);
        chat.saveEdit = async function (index) {
            const store = alpine.store("chatPro");
            if (!store._branchEdit) { return originalSave(index); }

            const pending = store._branchEdit;
            store._branchEdit = null;
            return store._saveBranchEdit(chat, pending);
        };

        const originalCancel = chat.cancelEdit.bind(chat);
        chat.cancelEdit = function () {
            alpine.store("chatPro")._branchEdit = null;
            return originalCancel();
        };

        this._patched = true;
        return true;
    },

    _fail(prefix, error) {
        console.error(`chat-pro: ${prefix}`, error);
        const text = String(error).replace(/[&<>"']/g, (ch) => ({
            "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
        }[ch]));

        const ui = Alpine.store("ui");
        ui.notice = `${prefix}: ${text}`;
        setTimeout(() => {
            if (ui.notice && ui.notice.startsWith(prefix)) { ui.notice = null; }
        }, 6000);
    }
});

document.addEventListener("alpine:init", () => {
    Alpine.store("chatPro", CHAT_PRO);
    setTimeout(() => CHAT_PRO.patch(), 0);
});

// no dock to place any more: the branches panel is a tab of the core left
// sidebar, which sizes itself. delegate is no longer hosted either, so it keeps
// its own panel again (delegate.js feature-detects chatPro.hostDelegate, which
// went away with chat_pro_dock.js)
document.addEventListener("alpine:initialized", () => {
    CHAT_PRO.patch();
});

// counters/siblings are refreshed when the open chat, its turn count, the tail
// turn's content, or the stream state move; a signature guard keeps the poll
// from hitting the backend while nothing changes
setInterval(() => {
    try {
        if (!CHAT_PRO._patched) { CHAT_PRO.patch(); }
        CHAT_PRO.refresh(false);
    } catch (error) { /* ignore */ }
}, 1500);


/* how many turns one jump brings in: the target, plus roughly half above and
 * below it, so the turn can be scrolled to the top of the viewport. */
const CP_JUMP_WINDOW = 20;

/* place the turn's top (minus the floating header) at the top of the viewport.
 *
 * the turns are laid out for real inside #messages (chat_nav.css overrides core's
 * content-visibility), so one assignment is enough; the loop only corrects when an
 * in-flight page load changed the height above the turn. a scroll that cannot move is
 * an edge (first/last turn, or a chat that fits) - the closest landing available. */
async function cpPlaceTurn(absIndex) {
    const el = document.getElementById("messages");
    if (!el) { return false; }

    const chat = window.Alpine && window.Alpine.store("chat");
    const inset = chat && typeof chat.headerInset === "function" ? chat.headerInset(el) : 0;
    const ui = window.Alpine && window.Alpine.store("ui");
    if (ui && typeof ui._stopPump === "function") { ui._stopPump(); }

    const find = () => el.querySelector(`[data-turn-index="${absIndex}"]`);

    for (let attempt = 0; attempt < 4; attempt += 1) {
        const node = find();
        if (!node) { return false; }

        const offset = node.getBoundingClientRect().top - el.getBoundingClientRect().top - inset;
        if (Math.abs(offset) <= 2) { return true; }

        const before = el.scrollTop;
        el.scrollTop = Math.max(0, before + offset);

        if (Math.abs(el.scrollTop - before) <= 1) {
            const settled = node.getBoundingClientRect().top - el.getBoundingClientRect().top - inset;
            return Math.abs(settled) <= 8;
        }

        await new Promise((resolve) => requestAnimationFrame(resolve));
    }

    const node = find();
    return !!node && Math.abs(node.getBoundingClientRect().top - el.getBoundingClientRect().top - inset) <= 4;
}

/* a jump installs the one page that holds the target and places it: one request, no walk,
 * no hold. the store's older-turn prefetch is already bounded by chat_nav's scroll-driven
 * loader (same page, both modules loaded), and core's sync can answer with resyncWindow()
 * after an install - which is why the switch paths wait for the window first (see
 * _graphWaitWindowSettled in chat_pro_graph.js). */
async function cpJumpToTurn(absIndex) {
    const chat = window.Alpine && window.Alpine.store("chat");
    if (!chat || !Number.isFinite(absIndex) || absIndex < 0) { return false; }

    const el = document.getElementById("messages");

    // already loaded and on screen: move to it, but only when the landing leaves loaded
    // content above the turn. at the very top of the scroll range the browser cannot anchor
    // a prepend, so a landing there hands the view to the prefetch (measured in chat_nav:
    // 26 pages, 72000px of drift); installing a page lands deeper and anchors normally.
    if (el) {
        const node = el.querySelector(`[data-turn-index="${absIndex}"]`);
        if (node) {
            const box = node.getBoundingClientRect();
            const frame = el.getBoundingClientRect();
            const onScreen = box.bottom > frame.top + 1 && box.top < frame.bottom - 1;
            const loadedAbove = Math.round(box.top - frame.top + el.scrollTop);

            if (onScreen && loadedAbove > 700) { return cpPlaceTurn(absIndex); }
        }
    }

    // half the window after the target: a page that ends at it leaves nothing below, so
    // scrolling it to the top clamps at the end of the document
    const tail = Math.floor(CP_JUMP_WINDOW / 2);
    const page = await simpleApiFetch(
        `/api/chat/turns?before=${absIndex + 1 + tail}&limit=${CP_JUMP_WINDOW}`
    );
    if (!page || !Array.isArray(page.turns) || !page.turns.length) { return false; }

    if (el) { el.classList.add("anchor-hidden"); }

    try {
        chat.applyTurnPage({
            turn_history: page.turns,
            turn_page: { start: page.start, total: page.total, has_more: page.has_more }
        }, false);

        await window.Alpine.nextTick();

        // the container still holds the old scroll position: the new window's first turns are
        // then instantly far above the fold and core's trim drops them, target included
        if (el) { el.scrollTop = 0; }

        // stay hidden while the window settles: the x-for mounts the target a tick later and
        // an older page may still be in flight, and every window change re-keys the list and
        // resets scrollTop - none of that should reach the reader
        const deadline = performance.now() + 2500;
        let lastHeight = -1;
        let stable = 0;

        while (performance.now() < deadline) {
            await new Promise((resolve) => requestAnimationFrame(resolve));

            if (!el || !el.querySelector(`[data-turn-index="${absIndex}"]`)) {
                stable = 0;
                lastHeight = -1;
                continue;
            }

            if (chat.loadingOlder) {
                stable = 0;
                lastHeight = -1;
                continue;
            }

            const height = el.scrollHeight;
            stable = height === lastHeight ? stable + 1 : 0;
            lastHeight = height;

            if (stable >= 3) { break; }
        }

        return await cpPlaceTurn(absIndex);
    } finally {
        if (el) { el.classList.remove("anchor-hidden"); }
    }
}

/* total turns in the open chat: core keeps a window in memory, so the count is
 * totalTurns, never turnHistory.length (that is only what is loaded). */
function cpTurnTotal(chat) {
    if (!chat) { return 0; }
    const loaded = (Number(chat.turnStart) || 0) + (chat.turnHistory || []).length;
    return Math.max(Number(chat.totalTurns) || 0, loaded);
}
