# #938 Shared navigation IA and shell boundary

This contract classifies navigation; it never grants route or Admin permissions.
The shared registry is frontend/src/lib/workspaceNavigation.ts.

| Tier | Shared entries | Surface |
|---|---|---|
| Core | Home, Analyze, Compare, History | Header routes / dashboard embedded modules |
| Monitoring | Sources, Costs | Header routes / dashboard embedded modules |
| Contextual core | Planning (/plan) | Existing standalone Header entry, not a dashboard module |
| Secondary | Asset context, Settings, Peer metrics | Existing Header utility routes |
| Secondary | Help | Header route / existing dashboard help dialog |
| Secondary | Goals, Carbon | Existing dashboard tools (Goals dialog / Carbon route) |
| Secondary actions | Beginner mode, reduced motion, ship tools | Existing dashboard controls, not routes |
| Contextual assistant | Assistant | Independently positioned launcher outside the navigation menu |

Header and dashboard show localized Core and Monitoring tier labels. Header
utility links and dashboard secondary controls are visibly under the localized
secondary-tools label. Links/buttons reference those labels through
aria-describedby; dashboard purpose descriptions remain present too. DOM
metadata alone is not the tier presentation.

The App pathname selects either the existing dashboard shell or the existing
BridgeWorkspaceShell/Header. Dashboard workspace selection stays owned by
HermesDashboard and does not remount it as a route. Header owns standalone
route matching through useMatch, including encoded/case/trailing-slash forms;
unknown subpaths do not claim an active known page. Dashboard owns the active
embedded-module state. Neither shell can change backend Admin authentication.

Planning is explicitly contextual: its current route/deep links and Header
entry remain intact, but #938 does not add a new Home route transition that
would discard an in-memory draft or implement a new embedded Planning module.
This is not a claim that an embedded Analyze module contains Header. Composition
and planning-flow integration belongs to the downstream composer work.

From a standalone core route, Home or another shared core route is one Header
action. From Home/embedded modules, Home and other shared modules are one
existing dashboard action. Existing route definitions and query/deep-link
semantics are unchanged. No per-pair reachability to every contextual tool is
invented as a new guarantee.

Mobile drawer/chrome/scroll redesign remains #947. Tier markers remain visible
in the existing mobile strip, using Fragments rather than new layout wrappers.
The standalone Header gives primary navigation its own wrapping row at every
width so tier labels cannot squeeze its last link out of view. Assistant keeps
its existing independent contextual position rather than pretending to be an
item inside the secondary menu.
