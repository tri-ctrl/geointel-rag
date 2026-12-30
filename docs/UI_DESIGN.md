# Glassmorphism
Dark navy/teal gradient, translucent panels, readable text, responsive layout. Current HTML includes source registry, upload, research, evidence and history. Future MapLibre workspace: persistent map, resizable research panel, citation inspector, source status and layer provenance. Empty states instead of fake map features. Support keyboard and reduced motion; verify contrast.

## Design authority
Use `design/prototypes/index.html` as the proposed visual reference, pending user approval. It is independent of the application runtime. Do not replace working API functionality with prototype behavior.

In the research workspace, **Globe** opens the world view and **Open station map** fits the selected layer. Keep the NASA imagery switch, attribution and loading, retry and enlargement notices beside the map. The station list provides keyboard selection. Suppress overlapping station codes at distant zooms. Keep imagery independent of the date filter, station permissions and research evidence.

Three-column desktop layout: workspace navigation and filters, central map or research content, right evidence assistant. Collapse to two columns on tablets and stacked panels on mobile. Navy background, translucent panels, teal accent, visible focus and amber missing-data states. Never use color alone for status. Government sources, analytics, history and evaluation have explicit empty states. The optional external basemap is reference context only. All query controls are prototype-only; production must connect authenticated APIs and enforce data access.
