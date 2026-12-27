"""The owner's page ("captain's seat"): one page that shows the tasks of
every business, and lets the owner tick things off.

The task store stays the truth. The page is a picture of the store plus a
place to leave edits; `sync.sync_once` carries edits into the store and
redraws the picture. See PAGE.md for the rules.
"""
