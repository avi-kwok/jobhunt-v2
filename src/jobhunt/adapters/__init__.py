"""Adapter package — importing it registers every built-in adapter."""

from .base import Adapter, get_adapter, register, registered_ats  # noqa: F401

# Import for side effect: each module registers its adapter class.
from . import greenhouse, lever, ashby, workday, amazon  # noqa: F401,E402
from . import (  # noqa: F401,E402
    apple, aptiv, avature, balyasny, bamboohr, calian, clinch, deel, descartes, deshaw,
    digitalrecruiters, dynatrace, eightfold, epic, gem, humi, ibm, icims, jazzhr, jobvite, kula,
    lucidvision, njoyn, oneqbit, oraclehcm, paradox, phenom, pinpoint, radancy, recruitee, rentec, rippling,
    shopify, smartrecruiters, smartrecruiters_careers, successfactors, successfactors_sitemap,
    symbotic, teamtailor, thrivehealth, simplify, workable,
)

__all__ = ["Adapter", "get_adapter", "register", "registered_ats"]
