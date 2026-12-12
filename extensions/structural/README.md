# Toposync Extension: Structural

Structural 2D tools and element types for the composition editor:

- Walls with named passages, windows and gate or door openings
- Virtual boundaries drawn as open paths in the composition editor
- Areas (rectangle/polygon)
- Area and wall variants

This extension's frontend is distributed as a prebuilt bundle (`remoteEntry.js`)
inside the wheel.

Walls and virtual boundaries participate in automatic crossing monitoring by default.
The element editor allows changing the name, participation and drawing uncertainty.
Drawing uncertainty defaults to 0.25 metres and appears as a band around the selected
element. A door or gate can override its wall's drawing uncertainty. Passage widths
remain the widths drawn in the composition.

The wall stores a gate as `kind: "door"` with `passage_kind: "gate"`. An older
editor can display the passage as a door and may discard the gate subtype, passage
name and drawing uncertainty when it saves the openings on the same wall.
