"""The WhatsApp connection: a thin adapter between WAHA and the Jarvis brain.

It listens to WAHA (read only), hands messages from the listed groups to
`Jarvis.handle`, and sends what lands in the outbox, slowly and within a
limit. It never changes the WAHA session, its webhooks or anything else on
the WAHA server. See docs/whatsapp-connection.md.
"""
