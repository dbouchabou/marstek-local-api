class Store:
    def __init__(self, hass, version, key): self.key = key; self.saved = None
    async def async_load(self): return None
    def async_delay_save(self, fn, delay): self.saved = fn()
