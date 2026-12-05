"""Φορτώνει όλα τα μοντέλα, ώστε το metadata (και το Alembic) να τα βλέπει όλα."""

import app.core.models  # noqa: F401
import app.modules.agreements.models  # noqa: F401
import app.modules.directory.models  # noqa: F401
import app.modules.finance.models  # noqa: F401
import app.modules.household.models  # noqa: F401
import app.modules.imports.models  # noqa: F401
import app.modules.mail.models  # noqa: F401
import app.modules.materials.models  # noqa: F401
import app.modules.notify.models  # noqa: F401
import app.modules.reminders.models  # noqa: F401
import app.modules.schedule.models  # noqa: F401
import app.modules.teaching.models  # noqa: F401
