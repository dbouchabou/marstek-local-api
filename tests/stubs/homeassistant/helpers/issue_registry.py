CREATED = {}
class IssueSeverity:
    WARNING = "warning"
def async_create_issue(hass, domain, issue_id, **kw): CREATED[issue_id] = kw
def async_delete_issue(hass, domain, issue_id): CREATED.pop(issue_id, None)
