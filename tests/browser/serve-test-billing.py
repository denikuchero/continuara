"""Local-only browser fixture. Fake gateway never ships as a production mode."""
import importlib.util
from pathlib import Path
import tempfile
import uvicorn
from codex_memory_hub.api import create_app
from codex_memory_hub.config import Settings

spec = importlib.util.spec_from_file_location('billing_test_helpers', Path(__file__).parents[1]/'test_billing.py')
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
with tempfile.TemporaryDirectory(prefix='continuara-billing-browser-') as root:
    app = create_app(Settings(database_path=Path(root)/'state.db',token_pepper='isolated-browser-fixture',allow_registration=True,secure_cookies=False,public_url='https://continuara.example',yookassa_test_shop_id='123456',yookassa_test_secret_key='test_fixture'))
    class Gateway(mod.FakeGateway):
        def fetch(self, payment_id):
            value = super().fetch(payment_id)
            value.update(status='succeeded',paid=True)
            return value
    app.state.billing.gateway = Gateway('123456')
    uvicorn.run(app, host='127.0.0.1', port=8794, access_log=False)
