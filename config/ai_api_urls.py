"""The Nasuru AI API, mounted at ``/api/ai/v1/``.

Each module adds its routes here as it is built (docs/nasuru-ai/build-checklist.md).
The version lives in the path so a breaking change ships as ``v2`` beside ``v1``
instead of breaking installed mobile apps.
"""

from django.urls import include, path, re_path
from rest_framework.routers import DefaultRouter

from apps.answerpacks import views as answerpack_views
from apps.billing import views as billing_views
from apps.candidates import views as candidate_views
from apps.catalogue import views as catalogue_views
from apps.coaching import views as coaching_views
from apps.core import ai_api
from apps.gamification import views as gamification_views
from apps.guidance import views as guidance_views
from apps.ingestion import views as ingestion_views
from apps.jobs import views as job_views
from apps.notify import views as notify_views
from apps.ops import views as ops_views
from apps.pathways import views as pathway_views
from apps.rules import views as rule_views
from apps.sources import views as source_views
from apps.taskq import views as taskq_views
from apps.tracking import views as tracking_views

# Staff routes, each gated on a named AdminProfile permission.
staff_router = DefaultRouter()
staff_router.register("sources", source_views.StaffSourceViewSet, basename="staff-source")
staff_router.register("review-items", source_views.StaffReviewItemViewSet, basename="staff-review-item")
staff_router.register("fx-rates", source_views.StaffFxRateViewSet, basename="staff-fx-rate")
staff_router.register("facts", source_views.StaffFactViewSet, basename="staff-fact")
staff_router.register("routes", rule_views.StaffRouteViewSet, basename="staff-route")
staff_router.register("rules", rule_views.StaffRuleVersionViewSet, basename="staff-rule")
staff_router.register("feeds", ingestion_views.StaffFeedViewSet, basename="staff-feed")
staff_router.register("postings", ingestion_views.StaffPostingViewSet, basename="staff-posting")
staff_router.register(
    "ingestion-runs", ingestion_views.StaffIngestionRunViewSet, basename="staff-ingestion-run"
)
staff_router.register("employers", job_views.StaffEmployerViewSet, basename="staff-employer")
staff_router.register("jobs", job_views.StaffJobViewSet, basename="staff-job")
staff_router.register("scam-reports", job_views.StaffScamReportViewSet, basename="staff-scam-report")
staff_router.register("programmes", catalogue_views.StaffProgrammeViewSet, basename="staff-programme")
staff_router.register(
    "programme-requirements", catalogue_views.StaffRequirementViewSet, basename="staff-requirement"
)
staff_router.register("intakes", catalogue_views.StaffIntakeViewSet, basename="staff-intake")
staff_router.register("scholarships", catalogue_views.StaffScholarshipViewSet, basename="staff-scholarship")
staff_router.register("handoffs", catalogue_views.StaffHandoffViewSet, basename="staff-handoff")
staff_router.register(
    "checklist-items", guidance_views.StaffChecklistItemViewSet, basename="staff-checklist-item"
)
staff_router.register("portal-fees", guidance_views.StaffPortalFeeViewSet, basename="staff-portal-fee")
staff_router.register(
    "credential-guides", guidance_views.StaffCredentialGuideViewSet, basename="staff-credential-guide"
)
staff_router.register("arrival-items", guidance_views.StaffArrivalItemViewSet, basename="staff-arrival-item")
staff_router.register("question-sets", coaching_views.StaffQuestionSetViewSet, basename="staff-question-set")
staff_router.register("plans", billing_views.StaffPlanViewSet, basename="staff-plan")
staff_router.register("route-costs", pathway_views.StaffRouteCostViewSet, basename="staff-route-cost")
staff_router.register("nationality-gates", rule_views.StaffGateViewSet, basename="staff-nationality-gate")

app_name = "ai"

urlpatterns = [
    path("meta/", ai_api.MetaView.as_view(), name="meta"),
    # Progress of long-running work: answer packs, CVs, checks (job-queue.md).
    path("tasks/<uuid:task_id>/", taskq_views.TaskStatusView.as_view(), name="task-status"),
    path("tasks/<uuid:task_id>/events/", taskq_views.TaskEventsView.as_view(), name="task-events"),
    path("tasks/<uuid:task_id>/cancel/", taskq_views.TaskCancelView.as_view(), name="task-cancel"),
    # Evidence, public by design (principles A1): source lines, facts, freshness.
    path("sources/<uuid:source_id>/", source_views.PublicSourceView.as_view(), name="source"),
    re_path(
        r"^facts/(?P<key>[a-z0-9]+(?:[._-][a-z0-9]+)*)/$", source_views.PublicFactView.as_view(), name="fact"
    ),
    path("trust/freshness/", source_views.FreshnessView.as_view(), name="freshness"),
    path("fx/convert/", source_views.ConvertView.as_view(), name="fx-convert"),
    # The candidate's own profile (docs/nasuru-ai/prd.md M0, M1).
    path("me/", candidate_views.MeView.as_view(), name="me"),
    path("me/profile/", candidate_views.ConfirmedProfileView.as_view(), name="me-profile"),
    path(
        "me/onboarding/complete/",
        candidate_views.OnboardingCompleteView.as_view(),
        name="me-onboarding-complete",
    ),
    path("me/documents/", candidate_views.DocumentListView.as_view(), name="me-documents"),
    path(
        "me/documents/expiring/",
        candidate_views.ExpiringDocumentsView.as_view(),
        name="me-documents-expiring",
    ),
    path(
        "me/documents/access-log/",
        candidate_views.DocumentAccessLogView.as_view(),
        name="me-documents-access-log",
    ),
    path(
        "me/documents/<uuid:document_id>/", candidate_views.DocumentDetailView.as_view(), name="me-document"
    ),
    path(
        "me/documents/<uuid:document_id>/download/",
        candidate_views.DocumentDownloadView.as_view(),
        name="me-document-download",
    ),
    # Resumable uploads and the funds checker (M5-1, M5-3).
    path("me/uploads/", candidate_views.UploadSessionListView.as_view(), name="me-uploads"),
    path("me/uploads/<uuid:session_id>/", candidate_views.UploadSessionView.as_view(), name="me-upload"),
    path(
        "me/uploads/<uuid:session_id>/chunks/<int:index>/",
        candidate_views.UploadChunkView.as_view(),
        name="me-upload-chunk",
    ),
    path(
        "me/uploads/<uuid:session_id>/complete/",
        candidate_views.UploadCompleteView.as_view(),
        name="me-upload-complete",
    ),
    path("me/funds-checks/", candidate_views.FundsCheckListView.as_view(), name="me-funds-checks"),
    # Data rights (D5): a copy of everything, and erasure.
    path("me/data/exports/", candidate_views.DataExportListView.as_view(), name="me-data-exports"),
    path(
        "me/data/exports/<uuid:export_id>/download/",
        candidate_views.DataExportDownloadView.as_view(),
        name="me-data-export-download",
    ),
    path("me/data/erase/", candidate_views.ErasureView.as_view(), name="me-data-erase"),
    path(
        "me/funds-checks/<uuid:check_id>/",
        candidate_views.FundsCheckDetailView.as_view(),
        name="me-funds-check",
    ),
    path("me/facts/", candidate_views.FactListView.as_view(), name="me-facts"),
    path("me/facts/viewed/", candidate_views.FactsViewedView.as_view(), name="me-facts-viewed"),
    path(
        "me/facts/confirm-viewed/",
        candidate_views.FactsConfirmViewedView.as_view(),
        name="me-facts-confirm-viewed",
    ),
    path("me/facts/<uuid:fact_id>/", candidate_views.FactDetailView.as_view(), name="me-fact"),
    path(
        "me/facts/<uuid:fact_id>/confirm/", candidate_views.FactConfirmView.as_view(), name="me-fact-confirm"
    ),
    path("me/facts/<uuid:fact_id>/reject/", candidate_views.FactRejectView.as_view(), name="me-fact-reject"),
    path("me/questionnaire/", candidate_views.QuestionnaireView.as_view(), name="me-questionnaire"),
    path("me/destination/", candidate_views.DestinationView.as_view(), name="me-destination"),
    path("me/occupation/", candidate_views.OccupationView.as_view(), name="me-occupation"),
    # The shareable profile: a portfolio page, and a resume in print.
    path("me/dashboard/", candidate_views.DashboardView.as_view(), name="me-dashboard"),
    path("me/public-profile/", candidate_views.PublicProfileSettingsView.as_view(), name="me-public-profile"),
    path(
        "me/public-profile/new-link/",
        candidate_views.PublicProfileNewLinkView.as_view(),
        name="me-public-profile-new-link",
    ),
    path("profiles/<slug:slug>/", candidate_views.PublicProfileView.as_view(), name="public-profile"),
    path(
        "me/occupation/suggestions/",
        candidate_views.OccupationSuggestionsView.as_view(),
        name="me-occupation-suggestions",
    ),
    # Eligibility (M1-8, M1-9, M1-13, M0-4).
    path("me/eligibility/", rule_views.EligibilityView.as_view(), name="me-eligibility"),
    path(
        "me/eligibility/<slug:route_code>/",
        rule_views.EligibilityDetailView.as_view(),
        name="me-eligibility-route",
    ),
    path("me/compare/", rule_views.CompareView.as_view(), name="me-compare"),
    path("me/changes/", rule_views.ChangesView.as_view(), name="me-changes"),
    path("me/points/<slug:scheme>/", rule_views.PointsView.as_view(), name="me-points"),
    path("tools/points/<slug:scheme>/", rule_views.PointsToolView.as_view(), name="points-tool"),
    path("tools/eligibility/", rule_views.EligibilityToolView.as_view(), name="tools-eligibility"),
    # The plan (M1-11) and the family share view (M0-7).
    path("me/plan/", pathway_views.PlanView.as_view(), name="me-plan"),
    path("me/plan/pathways/", pathway_views.PathwaysView.as_view(), name="me-pathways"),
    path("me/plan/todos/", pathway_views.TodoListView.as_view(), name="me-todos"),
    path("me/plan/todos/<uuid:todo_id>/", pathway_views.TodoView.as_view(), name="me-todo"),
    path("me/plan/share/", pathway_views.ShareLinkView.as_view(), name="me-plan-share"),
    path("me/journey/", gamification_views.JourneyView.as_view(), name="me-journey"),
    path("me/journey/seen/", gamification_views.JourneySeenView.as_view(), name="me-journey-seen"),
    path("share/<str:token>/", pathway_views.SharedPlanView.as_view(), name="shared-plan"),
    # Subscriptions (M0-5, M0-6).
    path("plans/", billing_views.PlansView.as_view(), name="plans"),
    path("me/subscription/", billing_views.SubscriptionView.as_view(), name="me-subscription"),
    path("me/subscription/checkout/", billing_views.CheckoutView.as_view(), name="me-subscription-checkout"),
    path("me/subscription/cancel/", billing_views.CancelView.as_view(), name="me-subscription-cancel"),
    # Verified jobs (M2-3, M2-4, M2-5).
    path("handoff/disclosure/", catalogue_views.HandoffDisclosureView.as_view(), name="handoff-disclosure"),
    path("me/handoffs/", catalogue_views.HandoffListView.as_view(), name="me-handoffs"),
    path(
        "me/handoffs/<uuid:handoff_id>/withdraw/",
        catalogue_views.HandoffWithdrawView.as_view(),
        name="me-handoff-withdraw",
    ),
    path("me/job-alerts/", job_views.JobAlertSettingsView.as_view(), name="me-job-alerts"),
    path("me/job-alerts/sent/", job_views.JobAlertHistoryView.as_view(), name="me-job-alerts-sent"),
    path("jobs/", job_views.JobListView.as_view(), name="jobs"),
    path("jobs/<uuid:job_id>/", job_views.JobDetailView.as_view(), name="job"),
    path("jobs/<uuid:job_id>/save/", job_views.SaveJobView.as_view(), name="job-save"),
    path("me/saved-jobs/", job_views.SavedJobsView.as_view(), name="me-saved-jobs"),
    path("jobs/<uuid:job_id>/report/", job_views.JobReportView.as_view(), name="job-report"),
    path("jobs/<uuid:job_id>/similar/", job_views.SimilarJobsView.as_view(), name="job-similar"),
    path("jobs/<uuid:job_id>/apply/", job_views.ApplyClickView.as_view(), name="job-apply"),
    path("me/job-searches/", job_views.JobSearchListView.as_view(), name="me-job-searches"),
    path("me/job-searches/<uuid:search_id>/", job_views.JobSearchDetailView.as_view(), name="me-job-search"),
    # Answer packs (M3-1–M3-7, US-301, US-305).
    path(
        "jobs/<uuid:job_id>/answer-pack/", answerpack_views.RequestPackView.as_view(), name="job-answer-pack"
    ),
    path("me/answer-packs/", answerpack_views.PackListView.as_view(), name="me-answer-packs"),
    path(
        "me/answer-packs/from-url/",
        answerpack_views.PackFromUrlView.as_view(),
        name="me-answer-pack-from-url",
    ),
    path("me/answer-packs/<uuid:pack_id>/", answerpack_views.PackDetailView.as_view(), name="me-answer-pack"),
    path(
        "me/answer-packs/<uuid:pack_id>/answers/<uuid:answer_id>/",
        answerpack_views.AnswerView.as_view(),
        name="me-answer-pack-answer",
    ),
    path(
        "me/answer-packs/<uuid:pack_id>/answers/<uuid:answer_id>/regenerate/",
        answerpack_views.RegenerateView.as_view(),
        name="me-answer-pack-answer-regenerate",
    ),
    # Interview practice (M5-7).
    path("me/coaching/sessions/", coaching_views.SessionListView.as_view(), name="me-coaching-sessions"),
    path(
        "me/coaching/sessions/<uuid:session_id>/",
        coaching_views.SessionView.as_view(),
        name="me-coaching-session",
    ),
    path(
        "me/coaching/sessions/<uuid:session_id>/answers/",
        coaching_views.AnswerView.as_view(),
        name="me-coaching-answer",
    ),
    # Guidance (M5-2, M5-8, M5-10–M5-12).
    path("guide/ask/", guidance_views.AskView.as_view(), name="guide-ask"),
    path("guide/answers/<uuid:answer_id>/", guidance_views.AnswerView.as_view(), name="guide-answer"),
    path("help/messages/", guidance_views.HelpMessageView.as_view(), name="help-messages"),
    path(
        "help/conversations/<uuid:conversation_id>/",
        guidance_views.HelpConversationView.as_view(),
        name="help-conversation",
    ),
    path("guide/fees/", guidance_views.FeesView.as_view(), name="guide-fees"),
    path("guide/credentials/", guidance_views.CredentialGuideSearchView.as_view(), name="guide-credentials"),
    path(
        "guide/credentials/<uuid:guide_id>/letter/",
        guidance_views.CredentialLetterView.as_view(),
        name="guide-credential-letter",
    ),
    path("guide/arrival/", guidance_views.ArrivalView.as_view(), name="guide-arrival"),
    path("me/checklists/<slug:route_code>/", guidance_views.ChecklistView.as_view(), name="me-checklist"),
    path(
        "me/credential-requests/",
        guidance_views.CredentialRequestListView.as_view(),
        name="me-credential-requests",
    ),
    path(
        "me/credential-requests/<uuid:request_id>/",
        guidance_views.CredentialRequestView.as_view(),
        name="me-credential-request",
    ),
    path("me/arrival/<uuid:item_id>/", guidance_views.ArrivalItemView.as_view(), name="me-arrival-item"),
    # The application board (M5-4, M5-5, M4-6).
    path("me/inbox/", tracking_views.InboxView.as_view(), name="me-inbox"),
    path("me/inbox/connect/", tracking_views.InboxConnectView.as_view(), name="me-inbox-connect"),
    path("me/inbox/callback/", tracking_views.InboxCallbackView.as_view(), name="me-inbox-callback"),
    path("me/inbox/sync/", tracking_views.InboxSyncView.as_view(), name="me-inbox-sync"),
    path("me/applications/", tracking_views.BoardView.as_view(), name="me-applications"),
    path("me/applications/<uuid:card_id>/", tracking_views.CardView.as_view(), name="me-application"),
    path(
        "me/applications/<uuid:card_id>/move/", tracking_views.MoveView.as_view(), name="me-application-move"
    ),
    re_path(
        r"^me/applications/(?P<card_id>[0-9a-f-]{36})/suggestions/(?P<suggestion_id>[0-9a-f-]{36})/(?P<decision>accept|dismiss)/$",
        tracking_views.SuggestionView.as_view(),
        name="me-application-suggestion",
    ),
    path("me/deadlines/", tracking_views.MyDeadlinesView.as_view(), name="me-deadlines"),
    path("me/deadlines/ics/", tracking_views.MyDeadlinesIcsView.as_view(), name="me-deadlines-ics"),
    # Notification settings and push devices (B15).
    path(
        "me/notifications/preferences/",
        notify_views.NotifyPreferencesView.as_view(),
        name="me-notify-preferences",
    ),
    path(
        "me/notifications/whatsapp/",
        notify_views.NotifyWhatsAppView.as_view(),
        name="me-notify-whatsapp",
    ),
    path(
        "me/notifications/whatsapp/test/",
        notify_views.NotifyWhatsAppTestView.as_view(),
        name="me-notify-whatsapp-test",
    ),
    path("me/devices/", notify_views.DeviceListView.as_view(), name="me-devices"),
    path("me/devices/<uuid:device_id>/", notify_views.DeviceDetailView.as_view(), name="me-device"),
    # Study: programmes you can get into, by total cost; scholarships (M4-1–M4-5).
    path("study/programmes/", catalogue_views.ProgrammeSearchView.as_view(), name="study-programmes"),
    path(
        "study/programmes/<uuid:programme_id>/",
        catalogue_views.ProgrammeDetailView.as_view(),
        name="study-programme",
    ),
    path("study/scholarships/", catalogue_views.ScholarshipSearchView.as_view(), name="study-scholarships"),
    path(
        "study/scholarships/featured/",
        catalogue_views.FeaturedScholarshipsView.as_view(),
        name="study-scholarships-featured",
    ),
    path(
        "study/scholarships/<uuid:scholarship_id>/",
        catalogue_views.ScholarshipDetailView.as_view(),
        name="study-scholarship",
    ),
    path("me/grade/", catalogue_views.GradeView.as_view(), name="me-grade"),
    path("tools/grade/", catalogue_views.GradeToolView.as_view(), name="tools-grade"),
    # The browser extension (M3-9): pairing from a signed-in session, then
    # endpoints that accept only the extension's scoped token.
    path(
        "me/extension/pairing-code/",
        answerpack_views.PairingCodeView.as_view(),
        name="me-extension-pairing-code",
    ),
    path(
        "me/extension/tokens/", answerpack_views.ExtensionTokenListView.as_view(), name="me-extension-tokens"
    ),
    path(
        "me/extension/tokens/<uuid:token_id>/",
        answerpack_views.ExtensionTokenView.as_view(),
        name="me-extension-token",
    ),
    path("extension/pair/", answerpack_views.ExtensionPairView.as_view(), name="extension-pair"),
    path("extension/me/", answerpack_views.ExtensionMeView.as_view(), name="extension-me"),
    path("extension/packs/", answerpack_views.ExtensionPacksView.as_view(), name="extension-packs"),
    path(
        "extension/packs/<uuid:pack_id>/", answerpack_views.ExtensionPackView.as_view(), name="extension-pack"
    ),
    path("extension/match/", answerpack_views.ExtensionMatchView.as_view(), name="extension-match"),
    path(
        "extension/check-page/",
        answerpack_views.ExtensionCheckPageView.as_view(),
        name="extension-check-page",
    ),
    path("extension/write/", answerpack_views.ExtensionWriteView.as_view(), name="extension-write"),
    path(
        "extension/write/<uuid:page_answers_id>/",
        answerpack_views.ExtensionWriteStatusView.as_view(),
        name="extension-write-status",
    ),
    path("extension/track/", answerpack_views.ExtensionTrackView.as_view(), name="extension-track"),
    # CVs and cover letters in each country's format (M3-8, US-303).
    path(
        "me/generated-documents/",
        answerpack_views.GeneratedDocumentListView.as_view(),
        name="me-generated-documents",
    ),
    path(
        "me/generated-documents/formats/",
        answerpack_views.DocumentFormatsView.as_view(),
        name="me-generated-document-formats",
    ),
    path(
        "me/generated-documents/<uuid:document_id>/",
        answerpack_views.GeneratedDocumentDetailView.as_view(),
        name="me-generated-document",
    ),
    path(
        "me/generated-documents/<uuid:document_id>/download/",
        answerpack_views.GeneratedDocumentDownloadView.as_view(),
        name="me-generated-document-download",
    ),
    # The CV studio editor (web.md §9): sections, bullets, and the summary or
    # the cover letter's body, each edited in place and re-rendered.
    path(
        "me/generated-documents/<uuid:document_id>/text/",
        answerpack_views.DocumentTextView.as_view(),
        name="me-generated-document-text",
    ),
    path(
        "me/generated-documents/<uuid:document_id>/sections/",
        answerpack_views.DocumentSectionsView.as_view(),
        name="me-generated-document-sections",
    ),
    path(
        "me/generated-documents/<uuid:document_id>/roles/<int:role_index>/bullets/",
        answerpack_views.DocumentRoleBulletsView.as_view(),
        name="me-generated-document-role-bullets",
    ),
    path(
        "me/generated-documents/<uuid:document_id>/bullets/<str:bullet_id>/toggle/",
        answerpack_views.DocumentBulletToggleView.as_view(),
        name="me-generated-document-bullet-toggle",
    ),
    path(
        "me/generated-documents/<uuid:document_id>/bullets/<str:bullet_id>/tighten/",
        answerpack_views.DocumentBulletTightenView.as_view(),
        name="me-generated-document-bullet-tighten",
    ),
    path(
        "me/generated-documents/<uuid:document_id>/bullets/<str:bullet_id>/restore/",
        answerpack_views.DocumentBulletRestoreView.as_view(),
        name="me-generated-document-bullet-restore",
    ),
    # The offer and CoS checker (M2-9) and the public scam list (M2-10).
    path("checks/offers/", job_views.OfferCheckListView.as_view(), name="offer-checks"),
    path("checks/offers/<uuid:check_id>/", job_views.OfferCheckDetailView.as_view(), name="offer-check"),
    path(
        "checks/offers/<uuid:check_id>/report/",
        job_views.OfferCheckReportView.as_view(),
        name="offer-check-report",
    ),
    path("checks/offers/<uuid:check_id>/save/", job_views.OfferSaveView.as_view(), name="offer-check-save"),
    # The free, no-account offer checker (web.md §3): paste text only, throttled.
    path("tools/offer-check/", job_views.PublicOfferCheckView.as_view(), name="tools-offer-check"),
    path(
        "tools/offer-check/<uuid:check_id>/",
        job_views.PublicOfferCheckDetailView.as_view(),
        name="tools-offer-check-detail",
    ),
    path("guide/job-offer/", job_views.JobOfferGuideView.as_view(), name="guide-job-offer"),
    path("scams/", job_views.PublicScamListView.as_view(), name="scams"),
    path("routes/", rule_views.RouteListView.as_view(), name="routes"),
    path("changes/", rule_views.PublicChangelogView.as_view(), name="changes"),
    path("routes/<slug:route_code>/", rule_views.RouteDetailView.as_view(), name="route"),
    path("staff/rule-variables/", rule_views.StaffVariablesView.as_view(), name="staff-rule-variables"),
    path("occupations/search/", candidate_views.OccupationSearchView.as_view(), name="occupation-search"),
    path("staff/freshness/", source_views.StaffFreshnessView.as_view(), name="staff-freshness"),
    # The staff console's operations (B20).
    path("staff/overview/", ops_views.OverviewView.as_view(), name="staff-overview"),
    path("staff/ats-health/", ops_views.AtsHealthView.as_view(), name="staff-ats-health"),
    path("staff/task-queue/", ops_views.TaskQueueView.as_view(), name="staff-task-queue"),
    path("staff/task-queue/replay/", ops_views.TaskReplayView.as_view(), name="staff-task-replay"),
    path("staff/candidates/", ops_views.CandidateSearchView.as_view(), name="staff-candidates"),
    path(
        "staff/candidates/<uuid:candidate_id>/",
        ops_views.CandidateSupportView.as_view(),
        name="staff-candidate",
    ),
    path(
        "staff/candidates/<uuid:candidate_id>/documents/<uuid:document_id>/open/",
        ops_views.CandidateDocumentOpenView.as_view(),
        name="staff-candidate-document",
    ),
    path(
        "staff/candidates/<uuid:candidate_id>/recompute/",
        ops_views.CandidateRecomputeView.as_view(),
        name="staff-candidate-recompute",
    ),
    path(
        "staff/candidates/<uuid:candidate_id>/extend/",
        ops_views.CandidateExtendView.as_view(),
        name="staff-candidate-extend",
    ),
    path("staff/", include(staff_router.urls)),
]
