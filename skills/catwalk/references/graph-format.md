# Graph format

```json
{
  "title": "Place order",
  "summary": "One or two sentences: what starts this flow and what it produces.",
  "groups": [{"id": "view", "title": "create_order", "src": "api/orders.py:12-17"}],
  "nodes": [
    {"id": "post", "kind": "event", "title": "POST /orders", "group": "view",
     "src": "api/orders.py:12-13", "match": "def create_order", "out": ["cart: Cart"]},
    {"id": "empty", "kind": "branch", "title": "Cart is empty?", "group": "view",
     "src": "api/orders.py:14", "match": "if not cart.items", "in": ["cart: Cart"]},
    {"id": "reject", "kind": "error", "title": "400 empty cart", "group": "view",
     "src": "api/orders.py:15", "match": "raise ValidationError"},
    {"id": "mail", "kind": "queue", "title": "Queue receipt email", "group": "view",
     "src": "api/orders.py:16", "match": "send_receipt.delay"}
  ],
  "edges": [
    {"from": "post", "to": "empty"},
    {"from": "post.cart", "to": "empty.cart"},
    {"from": "empty.true", "to": "reject"},
    {"from": "empty.false", "to": "mail"}
  ]
}
```

## Groups

One per function. `src` covers the whole function (at most 400 lines); the page shows it as a sheet beside its steps, and dims the lines no node covers. Every node in the group must lie inside that range. Leave `src` out for a group that isn't one function.

## Nodes

| Kind | Use for | Execution outputs |
|---|---|---|
| `event` | Entry point: route, task, signal handler, CLI command, click handler | `then` |
| `call` | A function call or a block of work | `then` |
| `branch` | A condition | `true`, `false` |
| `loop` | Iteration | `each`, `done` |
| `query` | Database or cache read/write | `then` |
| `external` | Third-party API, model provider, file storage | `then` |
| `queue` | Background dispatch | `then` |
| `value` | Pure value that only feeds data pins | none |
| `return` / `error` | The path ends with a result / an exception | none |

- `src`: `path:start-end` relative to `--root`, at most 80 lines. Only `external` may omit it.
- `match`: text copied from those lines. For a function's first node, use the bare function name, so callers can be checked against it.
- `exec`: replaces the default outputs. Use it for `try` (`["ok", "except"]`), `match`/`switch` (one per case), parallel starts, and a call you expand (`["into", "then"]`: `into` goes to the callee's first node, `then` continues the caller; playback uses these two names to come back after the callee returns).
- `in` / `out`: data pins as `"name: Type"`. Equal types get equal colours.
- `note`: what the title can't say: a side effect, a lock, a retry limit.

## Edges

- `from` defaults to the `then` pin and `to` defaults to the `exec` pin. Name other pins with a dot: `"empty.true"`, `"score.job"`.
- One wire per execution output. Data outputs may feed many inputs.
- Loop bodies wire back to the loop node.
- `via`: draws the wire dashed with this label. Use it where the caller's code doesn't name the callee: a Django signal, a Celery task name, an HTTP route, dependency injection. The label is your claim, so check the registration first.

## Errors and what they mean

| Message | Fix |
|---|---|
| `match … is not in …` | The line range is stale or guessed. Re-read the file |
| `…'s lines never mention …` | The caller doesn't call that. Fix the edge, or name the real mechanism in `via` |
| `not reachable from any event` | A missing edge, or a node from another flow. Wire it or drop it |
| `… wires leave one execution pin` | A hidden decision. Add the branch, or one named pin per target |
| `warning: … is not wired` | A path that ends silently. Confirm it in the code, then add the node or mention it in your reply |
