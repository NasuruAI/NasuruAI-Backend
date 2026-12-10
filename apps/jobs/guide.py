"""What a real job offer and sponsorship process looks like (web.md §7.4), for
the offer checker's "What a real CoS process looks like".

Every step cites the official page it comes from and when we last checked it.
A country's steps are written only once we've read its official guidance;
until then it gets the rules that hold everywhere, and says so.
"""

from __future__ import annotations

from datetime import date

from apps.candidates.models import DESTINATIONS

GOV_UK_YOUR_JOB = "https://www.gov.uk/skilled-worker-visa/your-job"
GOV_UK_COSTS = "https://www.gov.uk/skilled-worker-visa/how-much-it-costs"
GOV_UK_REGISTER = "https://www.gov.uk/government/publications/register-of-licensed-sponsors-workers"
GOV_UK_SKILLS_CHARGE = "https://www.gov.uk/uk-visa-sponsorship-employers/immigration-skills-charge"
GOV_UK_SPONSOR_GUIDANCE = (
    "https://www.gov.uk/government/publications/"
    "workers-and-temporary-workers-guidance-for-sponsors-part-2-sponsor-a-worker"
)

MIIG_VOCATIONAL = "https://www.make-it-in-germany.com/en/visa-residence/types/vocational-training"
MIIG_FIND_TRAINING = "https://www.make-it-in-germany.com/en/looking-for-foreign-professionals/training"
MIIG_JOBS = "https://www.make-it-in-germany.com/en/looking-for-foreign-professionals/jobs"
BA_AUSBILDUNG_SEARCH = "https://web.arbeitsagentur.de/ausbildungssuche"

#: The UK Skilled Worker route, from GOV.UK.
_GB = {
    "route": "Skilled Worker visa",
    "checked_on": date(2026, 9, 25),
    "steps": [
        {
            "title": "The employer is a licensed sponsor",
            "detail": (
                "Only employers the Home Office has licensed can sponsor you. They're listed on the "
                "register of licensed sponsors: search it for the company's exact name."
            ),
            "sources": [{"name": "GOV.UK: Register of licensed sponsors", "url": GOV_UK_REGISTER}],
        },
        {
            "title": "They offer you an eligible job",
            "detail": "The job has to be one the route allows and meet its salary rules.",
            "sources": [{"name": "GOV.UK: Skilled Worker visa, your job", "url": GOV_UK_YOUR_JOB}],
        },
        {
            "title": "They assign you a certificate of sponsorship",
            "detail": (
                "The certificate of sponsorship is an electronic record, not a physical document. It has "
                "a reference number, which you need for your visa application. A PDF or a photo of a "
                "'certificate' isn't the certificate."
            ),
            "sources": [{"name": "GOV.UK: Skilled Worker visa, your job", "url": GOV_UK_YOUR_JOB}],
        },
        {
            "title": "The employer pays the sponsorship costs",
            "detail": (
                "The employer must pay the immigration skills charge themselves. Sponsors can't pass "
                "sponsorship fees and costs on to you, and the Home Office can take away a sponsor's "
                "licence if they ask you to pay them."
            ),
            "sources": [
                {"name": "GOV.UK: Immigration skills charge", "url": GOV_UK_SKILLS_CHARGE},
                {"name": "GOV.UK: Guidance for sponsors, part 2", "url": GOV_UK_SPONSOR_GUIDANCE},
            ],
        },
        {
            "title": "You apply for the visa within 3 months",
            "detail": (
                "You apply on GOV.UK within 3 months of getting the certificate, using its reference "
                "number. You pay the application fee and the healthcare surcharge to the government "
                "when you apply, not to the employer or anyone else."
            ),
            "sources": [
                {"name": "GOV.UK: Skilled Worker visa, your job", "url": GOV_UK_YOUR_JOB},
                {"name": "GOV.UK: Skilled Worker visa, how much it costs", "url": GOV_UK_COSTS},
            ],
        },
    ],
    "red_flags": [
        "You're asked to pay for the job, the certificate of sponsorship or 'processing'.",
        "The 'certificate' arrives as a PDF or a picture and nobody mentions a reference number.",
        "The company isn't on the register of licensed sponsors under that name.",
    ],
}

#: Germany: the vocational-training (Ausbildung) offer process, from Make it in
#: Germany. Ausbildung is paid, employer-based training — the employer offers you
#: the place and you never pay for it — with German at B2 (B1 for some trades) the
#: real gate. The visa fee is paid to the German mission, not to anyone else.
_DE = {
    "route": "Working in Germany (incl. vocational training / Ausbildung)",
    "checked_on": date(2026, 12, 10),
    "steps": [
        {
            "title": "An employer offers you a training place — you don't pay for it",
            "detail": (
                "In the Ausbildung route a German employer takes you on and you sign a training "
                "contract (Ausbildungsvertrag). The training is paid: nursing trainees earn about "
                "€1,340–1,500 a month. You never pay an employer, school or agent for the place."
            ),
            "sources": [{"name": "Make it in Germany: Vocational training", "url": MIIG_VOCATIONAL}],
        },
        {
            "title": "You reach German at B2 (B1 for some trades) first",
            "detail": (
                "Nursing and most Ausbildung schools require German at CEFR B2, proven with a Goethe "
                "or telc certificate; a few trades start at B1. This is the real gate, so plan the "
                "language course before anything else."
            ),
            "sources": [{"name": "Make it in Germany: Vocational training", "url": MIIG_VOCATIONAL}],
        },
        {
            "title": "You apply for the visa at the German mission — fees go to the mission",
            "detail": (
                "With the training contract you apply for the vocational-training visa at the German "
                "embassy or consulate in Nigeria. The national (D) visa fee is about €75, paid to the "
                "mission when you apply — not in cash to an employer, school or 'agent'."
            ),
            "sources": [{"name": "Make it in Germany: Vocational training", "url": MIIG_VOCATIONAL}],
        },
        {
            "title": "Training leads to recognised, skilled work",
            "detail": (
                "You qualify in a recognised occupation and, after a few years of work, can move to a "
                "residence permit for skilled workers and towards settlement. The salary covers your "
                "living costs, so there is usually no blocked account to fund."
            ),
            "sources": [
                {"name": "Make it in Germany: Vocational training", "url": MIIG_VOCATIONAL},
                {"name": "Make it in Germany: Find trained professionals", "url": MIIG_FIND_TRAINING},
            ],
        },
    ],
    "red_flags": [
        (
            "You're asked to pay for an Ausbildungsplatz or a training contract — a real Ausbildung "
            "pays you, you never pay for the place."
        ),
        "An 'agent' promises a guaranteed training place for a fee, before any interview or German test.",
        (
            "You're told to send the visa fee in cash or to a personal account — the visa fee is paid "
            "to the German mission when you apply."
        ),
    ],
    "portals": [
        {"name": "Make it in Germany: Vocational training openings", "url": MIIG_FIND_TRAINING},
        {"name": "Bundesagentur für Arbeit: Ausbildung search (official)", "url": BA_AUSBILDUNG_SEARCH},
        {"name": "Make it in Germany: Jobs", "url": MIIG_JOBS},
    ],
}

#: Countries with a written offer guide, each a module-level dict above.
_WRITTEN = {"GB": _GB, "DE": _DE}

#: True wherever the job is. Not tied to one country's guidance.
RULES = [
    "Never pay an employer or a recruiter for a job, a sponsorship or a visa.",
    "Pay visa fees only on the government's official website, when you apply.",
    "Nobody can guarantee a visa: the government decides.",
    "Contact the company through its official website, not the email or phone number in the offer.",
]


def job_offer(country: str) -> dict:
    """The process for one destination: steps where we've written them, and the rules everywhere."""
    country = (country or "").upper()
    guide = _WRITTEN.get(country)
    body = {
        "country": country,
        "country_name": DESTINATIONS.get(country, country),
        "steps_written": guide is not None,
        "route": "",
        "checked_on": None,
        "steps": [],
        "red_flags": [],
        "portals": [],
        "rules": RULES,
    }
    if guide is not None:
        body.update(guide)
    return body
