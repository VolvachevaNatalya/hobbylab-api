_MAX_URL_LEN = 2048


def validate_http_url(v):
    """Accept None or an http(s) URL string; reject other schemes (javascript:, data:, etc.)."""
    if v is None:
        return v
    if not isinstance(v, str):
        raise ValueError("must be a string")
    if len(v) > _MAX_URL_LEN:
        raise ValueError(f"URL too long (max {_MAX_URL_LEN} characters)")
    if not (v.startswith("http://") or v.startswith("https://")):
        raise ValueError("must be an http or https URL")
    return v
