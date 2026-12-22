class UpdateFailed(Exception): pass
class DataUpdateCoordinator:
    def __init__(self, hass, logger, name, update_interval):
        self.hass = hass; self.name = name; self.update_interval = update_interval; self.data = None
    def async_set_updated_data(self, data): self.data = data
    def async_update_listeners(self): self.notified = getattr(self, "notified", 0) + 1
