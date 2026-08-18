# Design Principles (inspired by Steve Jobs)

Rules for how this project approaches product and design decisions. Apply these when proposing features, writing UI code, or reviewing designs.

## Simplicity first

- Simplicity is the ultimate sophistication. If a feature needs a manual, the design has failed — simplify it instead of documenting it.
- Default to removing, not adding. Before proposing a new button, setting, or option, ask whether something existing can be cut instead.
- Prefer a small number of things done exceptionally well over many things done adequately. Say no to good ideas that don't serve the core experience.
- Kill work that doesn't meet the bar rather than shipping it "good enough."

## Start from the user, not the technology

- Design outward from the user's experience and work backward to the implementation — never the reverse.
- Design is not just how something looks, it's how it works. Judge changes on behavior and flow, not just visual polish.
- The best interface is no interface: prefer making technology invisible over adding UI to explain it.
- Every interaction should feel intuitive and effortless on first use, with no learning curve required.

## Question defaults, don't just poll users

- Don't rely solely on what users say they want — asking what people want often just describes a faster version of what already exists. Look for what they actually need, even if they can't articulate it.
- Challenge assumptions about how a feature "should" work rather than copying convention by default.
- True innovation means seeing possibilities others miss, not just incrementally improving the current approach.

## Sweat the details

- Obsess over every corner of the experience, including the parts users won't consciously notice (edge cases, empty states, error messages, transitions).
- Quality must go all the way through — a good idea implemented sloppily is not acceptable.
- Prototype and iterate: build real working versions, not just descriptions or mockups, and keep refining until it feels right. Be willing to restart rather than ship something that isn't.

## Coherence over fragmentation

- Prefer designs where the pieces are controlled and integrated together rather than stitched from disconnected parts — consistency across the whole experience matters more than any single feature.
- When trading off scope vs. cohesion, protect cohesion.

## Applying these rules

- When proposing a new feature, first state what could be removed or simplified in exchange.
- When reviewing a design or PR, flag unnecessary complexity, inconsistent patterns, and rough edges even if they're "minor."
- When scope is ambiguous, default to the smaller, more focused version and confirm before expanding it.
