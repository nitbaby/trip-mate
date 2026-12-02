"""The specialist agents: label shown in the UI and the tools each one may call (enforced in code, not by the prompt)."""
AGENTS = {
    "docs": {"label": "Documents agent", "tools": {"search_docs"}},
    # live also gets search_docs (read-only) to resolve "my flight" / "my hotel" from the documents
    "live": {"label": "Live info agent",
             "tools": {"search_docs", "get_flight_status", "get_weather", "search_places", "convert_currency"}},
    "itinerary": {"label": "Itinerary agent", "tools": {"read_itinerary", "write_itinerary"}},
}
