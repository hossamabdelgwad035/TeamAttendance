"""Extensions bound by the application factory."""
from flask_login import LoginManager
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect
from .database import include_name, include_object, model_metadata, SCHEMA

db = SQLAlchemy(metadata=model_metadata())
migrate = Migrate(
    compare_type=True,
    render_as_batch=False,
    include_schemas=True,
    include_name=include_name,
    include_object=include_object,
    version_table_schema=SCHEMA,
)
login_manager = LoginManager()
csrf = CSRFProtect()


@login_manager.user_loader
def load_user(user_id):
    from .auth.store import get_user
    from .permissions import ROLES
    user = get_user(user_id)
    return user if user and user.is_active and user.role in ROLES else None
