# Progressive review example

These synthetic CLI snapshots show the same topic over two requests. The test supplied the English review through `memory meta --accept`. The next prompt offers only the second turn for review.

## Automatic capture

`````markdown
---
id: "20270101174756"
subject: "jwt / redis"
agent: "codex"
tags: [checkout, jwt, redis]
links: []
turns: 1
reviewed_turns: 0
---

# 20270101174756

## Summary

Request excerpt: Verifique se a expiração do JWT causa as desconexões no Redis.

Latest reply excerpt: O JWT estava correto. Corrigi o TTL do Redis e os 18 testes passaram.

## Handoff

Closing excerpt: Falta validar em produção.

## Transcript

### User:
````
timestamp: 202701011747
attachments: []

Verifique se a expiração do JWT causa as desconexões no Redis.
````

### Assistant:
````
timestamp: 202701011747
attachments: []

O JWT estava correto. Corrigi o TTL do Redis e os 18 testes passaram.

Falta validar em produção.
````
`````

## Accepted review

`````markdown
---
id: "20270101174756"
subject: "Redis session TTL correction"
agent: "codex"
tags: [checkout, redis, session-ttl]
links: []
turns: 1
reviewed_turns: 1
---

# 20270101174756

## Summary

JWT expiry was ruled out. The Redis session TTL was corrected and all 18 tests passed.

## Handoff

Validate session persistence in production.

## Transcript

### User:
````
timestamp: 202701011747
attachments: []

Verifique se a expiração do JWT causa as desconexões no Redis.
````

### Assistant:
````
timestamp: 202701011747
attachments: []

O JWT estava correto. Corrigi o TTL do Redis e os 18 testes passaram.

Falta validar em produção.
````
`````

## Next turn

`````markdown
---
id: "20270101174756"
subject: "Redis session TTL correction"
agent: "codex"
tags: [checkout, redis, session-ttl]
links: []
turns: 2
reviewed_turns: 1
---

# 20270101174756

## Summary

JWT expiry was ruled out. The Redis session TTL was corrected and all 18 tests passed.

Latest reply excerpt: Validar a persistência das sessões em produção.

## Handoff

Validate session persistence in production.

Closing excerpt: Validar a persistência das sessões em produção.

## Transcript

### User:
````
timestamp: 202701011747
attachments: []

Verifique se a expiração do JWT causa as desconexões no Redis.
````

### Assistant:
````
timestamp: 202701011747
attachments: []

O JWT estava correto. Corrigi o TTL do Redis e os 18 testes passaram.

Falta validar em produção.
````

### User:
````
timestamp: 202701011747
attachments: []

Qual é o próximo passo?
````

### Assistant:
````
timestamp: 202701011747
attachments: []

Validar a persistência das sessões em produção.
````
`````
