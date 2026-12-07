# -- AI GENERATED CODE (deepseek-v4.1-flash-1017-maya-s) :: 2026-11-14 harness:OpenLumara

"""chat-pro - extra options for the chat ui.

features:

1. fork - copy the open conversation up to one message into a brand-new chat
   (own chat_id, own panel entry, independent forever).

2. branch - an alternative continuation inside the *same* chat. the first
   branch turns the chat into a tree (see tree.py); after that the history file
   is the materialised active path and the tree holds the whole lineage, one
   copy of the shared prefix. `> ` on a message starts a variant:
     - assistant message: regenerate it, the old answer stays as variant 1
     - user message: edit it as a new variant (saving streams the reply)
   core's own Regenerate/Delete become branch-preserving for free, since the
   dropped tail is still in the tree.

design notes that keep this safe:
  - a plain chat stays a plain chat; tree.py only exists after the first branch
  - the tree is written atomically (temp + os.replace), so a crash can never
    truncate a chat
  - every switch resets token_usage / token_usage_mark / using_api_token_data,
    the same bookkeeping context.compress() resets
  - message ids ride in _metadata.chatpro_id, which context.get() strips before
    the API call and which core's message_edit keeps, so reconcile is a diff by
    id instead of by index
  - the history file (not the tree) is always what core reads, so with the
    module disabled the chat is simply its last active path
"""

import base64
import copy

import core

import channels.webui.api as webui

from .tree import ChatTree, answer_message, message_id, preview, stamp_id


class ChatPro(core.module.Module):

    category = "utilities"

    settings = {
        "enable_webui_extension": {
            "description": "Load this module's WebUI Extensions (fork/branch controls, the Branches sidebar tab).",
            "default": True
        },
        "enable_fork_button": {
            "description": "Show the fork button in the message action row (copy the chat up to that message into a new chat).",
            "default": True
        },
        "enable_branch_controls": {
            "description": "Show the branch control in the message action row (> to start a variant, < n/m > to navigate them).",
            "default": True
        },
        "graph_date_style": {
            "description": "How the branch graph writes a card's date.",
            "default": "auto",
            "type": "select",
            "options": {
                "auto": "Today as HH:MM, older as MM/DD HH:MM.",
                "day_month": "Always DD/MM HH:MM.",
                "month_day": "Always MM/DD HH:MM."
            }
        },
        "always_active": {
            "description": "Keep every chat on the branch tree from its first message, so core's own Regenerate/Delete preserve answers even before a branch is made. Costs a tree file, ids in every message and one reconcile per change; off by default.",
            "default": False
        },
        "fork_title_prefix": {
            "description": "Prefix of a fork's title, so forks are easy to spot in the chat list.",
            "default": "Fork: "
        },
        "copy_tags": {
            "description": "Copy the source chat's tags onto the fork.",
            "default": True
        },
        "add_fork_tag": {
            "description": "Add a tag of its own to the fork, in addition to any copied tags.",
            "default": True
        },
        "fork_tag": {
            "description": "The tag added to forks.",
            "default": "fork"
        }
    }

    # ----------------
    # helpers
    # ----------------
    def _fork_title(self, title):
        prefix = str(self.config.get("fork_title_prefix") or "Fork: ")
        source = str(title or "").strip() or "New chat"
        return f"{prefix}{source}"[:120]

    def _fork_tags(self, tags):
        copied = []
        if self.config.get("copy_tags", True):
            copied = [str(tag).strip() for tag in (tags or []) if str(tag).strip()]

        if self.config.get("add_fork_tag", True):
            tag = str(self.config.get("fork_tag") or "fork").strip()
            if tag and tag not in copied:
                copied.append(tag)

        return copied

    def _tree(self, chat_id):
        return ChatTree(self.channel, chat_id)

    def _always_active(self):
        return bool(self.config.get("always_active", False))

    def _check_idle(self, ws_mgr):
        """every branch operation rewrites the open chat: never while streaming"""
        if ws_mgr is not None and ws_mgr.stream_state != "idle":
            return "a response is still streaming - stop it before branching"
        return None

    def _history_replaced(self, messages):
        """persist a directly-written history and advance the bookkeeping core
        caches on: revision is bumped on every mutation (messages.py), and a
        non-None mutated_below forbids the incremental turn regroup, because
        after a replacement any index may differ from the cached one."""
        messages.data.save()
        messages.revision += 1
        messages.mutated_below = 0

    # a regenerate branch re-sends the prompt so the model answers it again, and
    # core stores that re-send as a brand-new message: the send path reduces a
    # dict message to its content (channel._send_preprocess), so the _metadata
    # carrying the node id never reaches the stored copy. On a patched core the
    # id survived (localtest's "regenerate keeps attachments"), the prompt stayed
    # one node and the answers became the siblings - the fork sat on the answer,
    # which is where the user replaced it. On clean core the re-sent prompt
    # becomes a second child of the previous turn, and the variant stepper lands
    # on the prompt row instead of under the new answer.
    # _route_branch records the node id it is about to lose; the next state
    # refresh stamps it back into the stored message before reconcile folds the
    # history in, so the prompt stays shared and the answers - the messages that
    # really differ - are the siblings again.
    _adopt = None

    def _adopt_prompt(self, chat_id, tree, messages):
        """stamp a pending node id into the re-sent prompt; True when it was stamped"""
        pending = self._adopt
        if not pending:
            return False

        if pending.get("chat") != str(chat_id) or pending.get("node") not in tree.nodes:
            self._adopt = None
            return False

        index = pending.get("index", -1)
        if index < 0 or index >= len(messages):
            # the stream has not stored the prompt yet: wait for it, but not
            # forever - a stopped or failed stream must not hold the marker open
            pending["tries"] = pending.get("tries", 0) + 1
            if pending["tries"] > 40:
                self._adopt = None
            return False

        message = messages[index]
        if message.get("role") != "user" or message_id(message):
            # not the message we are waiting for (or it already carries an id:
            # some other path stored it and there is nothing to adopt)
            self._adopt = None
            return False

        # the same prompt text, untouched: anything else means the chat moved on
        # and this adoption no longer describes it
        if self._message_text(message) != pending.get("text"):
            self._adopt = None
            return False

        stamp_id(message, pending["node"])
        self._adopt = None
        return True

    async def _build_variant_message(self, channel, content, files, filenames):
        """the user message of an edited variant. deliberately carries no
        chatpro_id, so the node it becomes is a *sibling* of the original."""
        file_list = files if isinstance(files, list) else []
        files_dict = None
        if file_list:
            files_dict = {
                entry.get("name"): base64.b64decode(entry.get("data") or "")
                for entry in file_list
                if isinstance(entry, dict) and entry.get("name")
            }

        if isinstance(content, list):
            blocks = [block for block in content if isinstance(block, dict)]
            names = list(filenames or [])
            if files_dict:
                processed = await channel._process_multimodal(message=None, files=files_dict)
                blocks = blocks + list(processed.get("content") or [])
                names = names + list((processed.get("_metadata") or {}).get("filenames") or [])
            message = {"role": "user", "content": blocks}
            if names:
                message["_metadata"] = {"filenames": names}
            return message

        text = "" if content is None else str(content)
        if files_dict:
            return await channel._process_multimodal(message=text, files=files_dict)
        return text

    # ----------------
    # fork
    # ----------------
    @webui.route("fork", method="POST")
    async def _route_fork(self, body=None, query=None):
        """copy the open chat up to and including message `index` into a new chat"""
        channel = self.channel
        if channel is None:
            return self.result("no active channel", success=False)

        ws_mgr = getattr(channel, "websocket_manager", None)
        if ws_mgr is not None and ws_mgr.stream_state != "idle":
            return self.result("a response is still streaming - stop it before forking", success=False)

        chat = channel.context.chat
        if chat.current is None:
            return self.result("no chat is currently loaded", success=False)

        payload = body if isinstance(body, dict) else {}
        try:
            index = int(payload.get("index"))
        except (TypeError, ValueError):
            return self.result("missing or invalid message index", success=False)

        source = chat.get()
        history = await chat.messages.get()

        if index < 0 or index >= len(history):
            return self.result(f"message index {index} is out of range (0..{len(history) - 1})", success=False)

        cut = copy.deepcopy(list(history)[:index + 1])
        source_id = source.get("id")
        category = source.get("category") or "general"
        metadata = copy.deepcopy(source.get("metadata") or {})
        tags = list(source.get("tags") or [])
        title = self._fork_title(source.get("title"))

        new_id = await chat.new(category=category, title=title, metadata=metadata)

        chat.messages.data.load(cut)
        self._history_replaced(chat.messages)

        chat.data[chat.current]["tags"] = self._fork_tags(tags)
        chat.data.save()

        self.log("chat-pro", f"forked {source_id} at message {index} -> {new_id} ({len(cut)} messages)")

        if ws_mgr is not None:
            ws_mgr.active_chat_id = new_id
            await ws_mgr.broadcast({"type": "chat_switched", "id": new_id})

        return {"id": new_id, "title": title, "messages": len(cut), "source": source_id}

    # ----------------
    # branches
    # ----------------
    @webui.route("state")
    async def _route_state(self, body=None, query=None):
        """branch state of the open chat: variants per message + the whole tree"""
        channel = self.channel
        if channel is None:
            return self.result("no active channel", success=False)

        chat = channel.context.chat
        if chat.current is None:
            return {
                "has_tree": False,
                "chat_id": None,
                "branches": [],
                "branch_points": 0,
                "variants": {},
                "index_ids": {},
                "turn_index": {},
                "turn_total": 0,
                "active": [],
            }

        chat_id = chat.get("id")
        messages = await chat.messages.get()
        tree = self._tree(chat_id)

        if tree.load():
            # a regenerate branch re-sent the prompt: hand it back the node it
            # already had before the history is folded in (see _adopt_prompt)
            if self._adopt_prompt(chat_id, tree, messages):
                chat.messages.data.save()

            if tree.reconcile(messages):
                # ids were just stamped into the live history: persist them, or
                # the next reconcile would have to guess
                chat.messages.data.save()
                tree.save()
        elif self._always_active() and messages:
            # always-active: this chat becomes a tree at its first message, so
            # core's own regenerate/delete keep the dropped answers as variants
            # even though the user never made a branch
            tree.capture(messages)
            chat.messages.data.save()
            tree.save()
            self.log("chat-pro", f"chat {chat_id} is always-active ({len(tree.nodes)} messages)")
        else:
            return {
                "has_tree": False,
                "chat_id": chat_id,
                "variants": {},
                "nodes": [],
                "active": [],
                "index_ids": {},
                "turn_index": {},
                "turn_total": 0,
            }

        state = tree.state()
        # live message index -> node id. the client cannot read chatpro_id off
        # its own turn objects: turn_hash() ignores _metadata, so mergeTurnHistory
        # keeps the stale turn and the id would never show up. indices always
        # match the list the client just loaded.
        state["index_ids"] = {str(index): node_id for index, node_id in enumerate(tree.active)}

        # live message index -> ABSOLUTE turn index in the grouped history.
        # core only keeps a window of turns in memory now (chat.turnStart +
        # turnHistory, and data-turn-index is the absolute index), so a node
        # outside that window has no turn index the client could derive by
        # itself. the grouping the webui renders is available right here, so map
        # it once per state refresh: node -> message index (index_ids, inverted)
        # -> turn index. a position here is the same number the DOM carries.
        turn_index = {}
        try:
            history = await channel.group_history()
            for position, turn in enumerate(history):
                first = turn.get("first_message_index")
                if not isinstance(first, int):
                    continue

                last = turn.get("last_message_index")
                if not isinstance(last, int) or last < first:
                    last = first

                for message_index in range(first, last + 1):
                    turn_index[str(message_index)] = position

            state["turn_total"] = len(history)
        except Exception as e:
            self.log("chat-pro", f"could not map message indexes to turns: {core.detail_error(e)}")
            state["turn_total"] = 0

        state["turn_index"] = turn_index
        state.update({"has_tree": True, "chat_id": chat_id})
        return state

    @webui.route("branch", method="POST")
    async def _route_branch(self, body=None, query=None):
        """start an alternative continuation at a message

        body:
            {"mode": "regenerate", "index": <first message of an assistant turn>}
            {"mode": "edit", "index": <a user message>, "content": ..., "filenames": [...], "files": [...]}
        """
        channel = self.channel
        ws_mgr = getattr(channel, "websocket_manager", None)
        if ws_mgr is None:
            return self.result("branching needs the webui channel", success=False)

        problem = self._check_idle(ws_mgr)
        if problem:
            return self.result(problem, success=False)

        payload = body if isinstance(body, dict) else {}
        mode = str(payload.get("mode") or "")
        try:
            index = int(payload.get("index"))
        except (TypeError, ValueError):
            return self.result("missing or invalid message index", success=False)

        chat = channel.context.chat
        if chat.current is None:
            return self.result("no chat is currently loaded", success=False)

        chat_id = chat.get("id")
        messages = await chat.messages.get()
        if index < 0 or index >= len(messages):
            return self.result(f"message index {index} is out of range", success=False)

        # validate before touching anything: a rejected request must not leave a
        # freshly captured tree behind
        role = messages[index].get("role")
        if mode == "regenerate" and role != "assistant":
            return self.result("regenerate variants only apply to an assistant turn", success=False)
        if mode == "edit" and role != "user":
            return self.result("edited variants only apply to a user message", success=False)
        if mode not in ("regenerate", "edit"):
            return self.result("unknown branch mode", success=False)

        user_index = None
        user_message = None
        if mode == "regenerate":
            # the assistant turn starts at `index`; its prompt is the user message
            # before it, and that prompt is re-sent so the model answers it again.
            # the send path stores the re-send as a new message (clean core's
            # _send_preprocess reduces a dict message to its content), so the
            # prompt's node id would not survive the trip: _adopt_prompt hands it
            # back on the next state refresh, which keeps the prompt one node and
            # puts the fork on the answers. ChatTree._rehang_prompt_forks is the
            # same correction done at read time, for trees already duplicated.
            user_index = await chat.messages.get_last_message_with_role("user", cutoff_index=index)
            if user_index < 0:
                return self.result("no user message to regenerate from", success=False)

            user_message = dict(await chat.messages.get(user_index))
            if not user_message.get("content") and not (user_message.get("_metadata") or {}).get("filenames"):
                return self.result("that message has no content to re-send", success=False)

        # first branch activates the chat: the live history becomes the tree
        tree = self._tree(chat_id)
        if tree.load():
            tree.reconcile(messages)
        else:
            tree.capture(messages)
            self.log("chat-pro", f"chat {chat_id} became a tree ({len(tree.nodes)} messages)")
        # persist the history first: the ids were just stamped into it, and a tree
        # written before its history would keep nodes no message carries (an
        # interrupted write would then show phantom roots on the next reconcile)
        chat.messages.data.save()
        tree.save()

        if mode == "regenerate":
            # the id reconcile/capture just stamped onto the prompt is the one the
            # re-sent copy has to keep (see _adopt_prompt): the fork must land on
            # the answers, not duplicate the prompt. delete_from truncates the
            # history at user_index and start_stream appends the prompt back, so
            # the new copy lands on that very index - which is how _adopt_prompt
            # finds it.
            adopted_id = message_id(messages[user_index])
            self._adopt = {
                "chat": str(chat_id),
                "node": adopted_id,
                "index": user_index,
                "text": self._message_text(messages[user_index]),
            } if adopted_id else None

            await chat.messages.delete_from(user_index)
            await ws_mgr.broadcast({"type": "sync"})
            await ws_mgr.start_stream(channel, chat_id, user_message)

            return {"mode": "regenerate", "index": index, "messages": len(tree.nodes)}

        if mode == "edit":
            message = await self._build_variant_message(
                channel,
                payload.get("content"),
                payload.get("files"),
                payload.get("filenames"),
            )

            # the edited prompt replaces this one as a *sibling*: drop the message
            # and everything under it, then send the new prompt as a normal turn
            await chat.messages.delete_from(index)
            await ws_mgr.broadcast({"type": "sync"})
            await ws_mgr.start_stream(channel, chat_id, message)

            return {"mode": "edit", "index": index, "messages": len(tree.nodes)}

        return self.result("unknown branch mode", success=False)

    @webui.route("switch", method="POST")
    async def _route_switch(self, body=None, query=None):
        """make one branch (and the continuation it prefers) the open chat"""
        channel = self.channel
        ws_mgr = getattr(channel, "websocket_manager", None)
        problem = self._check_idle(ws_mgr)
        if problem:
            return self.result(problem, success=False)

        payload = body if isinstance(body, dict) else {}
        node_id = str(payload.get("node") or "")
        if not node_id:
            return self.result("missing branch node", success=False)

        chat = channel.context.chat
        if chat.current is None:
            return self.result("no chat is currently loaded", success=False)

        tree = self._tree(chat.get("id"))
        if not tree.load():
            return self.result("this chat has no branches", success=False)

        tree.reconcile(await chat.messages.get())

        try:
            tree.switch(node_id)
        except ValueError as e:
            return self.result(str(e), success=False)

        messages = tree.materialize()
        chat.messages.data.load(messages)
        self._history_replaced(chat.messages)
        tree.save()

        # a switch is a different timeline: the cached API measurement (and its
        # message-count mark) described the old one, exactly like compress()
        if chat.current is not None:
            chat.data[chat.current]["token_usage"] = 0
            chat.data[chat.current]["token_usage_mark"] = 0
            chat.data.save()
        channel.context.using_api_token_data = False

        self.log("chat-pro", f"switched chat {chat.get('id')} to branch {node_id} ({len(messages)} messages)")

        if ws_mgr is not None:
            await ws_mgr.broadcast({"type": "sync"})
            await ws_mgr.push_context_update()

        return {"node": node_id, "messages": len(messages)}

    @webui.route("prune", method="POST")
    async def _route_prune(self, body=None, query=None):
        """permanently remove an off-path branch and everything under it"""
        channel = self.channel
        ws_mgr = getattr(channel, "websocket_manager", None)
        problem = self._check_idle(ws_mgr)
        if problem:
            return self.result(problem, success=False)

        payload = body if isinstance(body, dict) else {}
        node_id = str(payload.get("node") or "")
        if not node_id:
            return self.result("missing branch node", success=False)

        chat = channel.context.chat
        if chat.current is None:
            return self.result("no chat is currently loaded", success=False)

        tree = self._tree(chat.get("id"))
        if not tree.load():
            return self.result("this chat has no branches", success=False)

        if tree.reconcile(await chat.messages.get()):
            chat.messages.data.save()

        try:
            removed = tree.prune(node_id)
        except ValueError as e:
            return self.result(str(e), success=False)

        tree.save()
        self.log("chat-pro", f"pruned branch {node_id} of chat {chat.get('id')} ({removed} messages)")

        return {"removed": removed}

    @staticmethod
    def _message_text(message):
        """the plain text of a message, blocks joined: what a card or the hover
        miniature can say about it"""
        content = message.get("content")
        if isinstance(content, list):
            return "\n\n".join(str(block.get("text")) for block in content
                               if isinstance(block, dict) and block.get("type") == "text" and block.get("text"))
        return str(content or "")

    @classmethod
    def _answer_message(cls, nodes, group):
        """the message a turn stands for: the assistant's final answer when the
        chain has one, otherwise the last message carrying text (a tool-only
        step, a tool result). never the step list.

        one implementation, in tree.py: the branch panel quotes the same message the
        graph card previews, so a row and its card can never disagree.
        """
        return answer_message(nodes, group)

    @webui.route("node")
    async def _route_node(self, body=None, query=None):
        """one turn's text, for the hover miniature

        the graph payload deliberately carries only a short preview, and the
        full text of an off-path message exists nowhere but the tree file, so it
        is fetched per hover and cached client-side.
        """
        channel = self.channel
        if channel is None:
            return self.result("no active channel", success=False)

        chat = channel.context.chat
        if chat.current is None:
            return self.result("no chat is currently loaded", success=False)

        params = query if isinstance(query, dict) else {}
        node_id = str(params.get("id") or "")
        if not node_id:
            return self.result("missing node id", success=False)

        tree = self._tree(chat.get("id"))
        if not tree.load():
            return self.result("this chat has no branches", success=False)

        tree.reconcile(await chat.messages.get())
        turns, turn_of_node = tree.turns()

        # a node in the middle of a chain still resolves to its turn
        turn = next((item for item in turns if item["id"] == node_id), None)
        if turn is None:
            owner = turn_of_node.get(node_id)
            turn = next((item for item in turns if item["id"] == owner), None)
        if turn is None:
            return self.result("unknown branch node", success=False)

        message = self._answer_message(tree.nodes, turn["nodes"])
        metadata = message.get("_metadata") or {}

        return {
            "id": turn["id"],
            "role": message.get("role") or "?",
            "content": self._message_text(message)[:8000],
            "time": metadata.get("timestamp"),
            "steps": max(0, len(turn["nodes"]) - 1),
        }

    @webui.route("graph")
    async def _route_graph(self, body=None, query=None):
        """the whole tree as *light* nodes, for the canvas

        `state` collapses to fork points on purpose (a 113-message chat must stay
        a handful of rows); a canvas needs every node, so this is a separate and
        much heavier payload - fetched only while the graph modal is open, never
        by the poll. previews are capped, and no content / reasoning / tool output
        travels: single messages can be hundreds of KB.
        """
        channel = self.channel
        if channel is None:
            return self.result("no active channel", success=False)

        chat = channel.context.chat
        if chat.current is None:
            return self.result("no chat is currently loaded", success=False)

        chat_id = chat.get("id")
        messages = await chat.messages.get()
        tree = self._tree(chat_id)

        if tree.load():
            if tree.reconcile(messages):
                chat.messages.data.save()
                tree.save()
        elif self._always_active() and messages:
            tree.capture(messages)
            chat.messages.data.save()
            tree.save()
        else:
            return {"nodes": [], "roots": [], "active": [], "stats": {"nodes": 0, "branches": 0}}

        # one card per *turn*, not per step: a user message, or a whole assistant
        # chain (answer + tool calls + tool results). see ChatTree.turns().
        turns, turn_of_node = tree.turns()
        on_path = set(tree.active)

        def message_of(node_id):
            return (tree.nodes.get(node_id) or {}).get("message") or {}

        def model_only(node_id):
            return bool((message_of(node_id).get("_metadata") or {}).get("hide"))

        # messages flagged hide exist for the model's context only (screenshots,
        # injected data): core's group_history drops them, so the chat never renders
        # one. a card for such a message is a card with nothing behind it, and its
        # child redraws the same turn one step later - 21 of those were 42 cards the
        # chat does not show, and the depth that made a click land on the first
        # message (post-mortem 20). skip those turns and re-parent across them; the
        # history and the tree are untouched, this is a display decision only.
        hidden = {turn["id"] for turn in turns
                  if turn["nodes"] and all(model_only(node_id) for node_id in turn["nodes"])}

        def visible_turn(node_id):
            """the nearest card that *renders*, walking up past the hidden ones"""
            guard = 0
            while node_id and node_id in tree.nodes and guard < 5000:
                turn_id = turn_of_node.get(node_id)
                if turn_id and turn_id not in hidden:
                    return turn_id
                node_id = (tree.nodes.get(node_id) or {}).get("parent")
                guard += 1
            return None

        cards = []
        for turn in turns:
            if turn["id"] in hidden:
                continue

            group = turn["nodes"]
            start = turn["id"]
            start_message = message_of(start)
            answer = self._answer_message(tree.nodes, group)

            # a turn carrying the compression signal is the handoff summary
            compressed = any(
                ((message_of(node_id).get("_metadata") or {}).get("signal") == "SUMMARIZATION_CUTOFF")
                for node_id in group
            )

            parent_node = (tree.nodes.get(start) or {}).get("parent")
            cards.append({
                "id": start,
                "parent": visible_turn(parent_node) if parent_node else None,
                "seq": (tree.nodes.get(start) or {}).get("seq", 0),
                "role": start_message.get("role") or "?",
                "preview": preview(answer, 220),
                "time": (message_of(group[-1]).get("_metadata") or {}).get("timestamp"),
                "steps": max(0, len(group) - 1),
                "compressed": compressed,
                "tool": any(message_of(node_id).get("role") == "tool" or message_of(node_id).get("tool_calls")
                            for node_id in group),
                "on_path": start in on_path,
                "children": 0,
            })

        counts = {}
        for card in cards:
            if card["parent"]:
                counts[card["parent"]] = counts.get(card["parent"], 0) + 1
        for card in cards:
            card["children"] = counts.get(card["id"], 0)

        active_turns = []
        for node_id in tree.active:
            turn_id = turn_of_node.get(node_id)
            if turn_id and turn_id not in hidden and turn_id not in active_turns:
                active_turns.append(turn_id)

        return {
            "nodes": cards,
            "roots": [card["id"] for card in cards if not card["parent"]],
            "active": active_turns,
            "stats": {"nodes": len(cards), "branches": sum(1 for card in cards if card["children"] > 1)},
        }
