# Electron renderer platform boundary

Defines and validates the complete preload surface. The bridge exposes fixed app
metadata, fixed window controls, bounded desktop notifications, and lifecycle events.
It deliberately contains no generic invoke/send method and no HTTP, shell, process,
filesystem, Git, credential, or arbitrary URL capability.

Backend services continue through `platform-browser` and the same generated
`ServiceCatalog`; Electron does not start or duplicate the Harness service.
The Electron adapter runs the same app-contract conformance suite as the browser
adapter, including normalized metadata and identical typed failure semantics.
