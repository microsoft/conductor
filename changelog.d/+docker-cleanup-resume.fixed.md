Docker workspace cleanup now stops runners independently of MCP closure and
checks that consumers have released a workspace before removing its volume.
An unconfirmed Docker write can hold the local claim and block another
attempt while the owner is alive.
