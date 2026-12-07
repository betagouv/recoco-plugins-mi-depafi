import csv

from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.db.models import Count, Exists, OuterRef, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.generic import ListView, TemplateView, View
from django_filters.views import BaseFilterView, FilterView

from recoco.apps.geomatics.models import Region
from recoco.apps.geomatics.serializers import RegionSerializer
from recoco.apps.projects.models import Project
from recoco.apps.projects.views.detail import ProjectDetailBaseView
from recoco.apps.resources.models import Resource
from recoco.utils import has_perm, has_perm_or_403

from .filters import CrmRealisationFilter, RealisationFilter
from .forms import DepafiProjectPerimeterForm, RealisationForm
from .models import (
    DepafiProject,
    Realisation,
    RealisationDocument,
    RealisationLike,
    RealisationPhoto,
)
from .signals import realisation_deleted, realisation_published


def notify_if_published(realisation, old_status, user):
    """Send realisation_published if the realisation just became PUBLISHED.

    Single source of truth for the draft -> published transition, shared by
    the create/update forms and the one-click publish action.
    """
    if (
        old_status != Realisation.PUBLISHED
        and realisation.status == Realisation.PUBLISHED
    ):
        realisation_published.send(
            sender=Realisation,
            realisation=realisation,
            published_by=user,
        )


class RealisationWriteMixin:
    """Permissions for realisation write views (create, update, delete).

    Realisations are project content (photos, documents): whoever may manage
    the project documents may manage its realisations. This covers
    collaborators of accepted projects, advisors/observers, and site staff
    through guardian's staff bypass (see recoco.apps.home.models).
    """

    def check_permissions(self):
        has_perm_or_403(self.request.user, "projects.manage_documents", self.object)

    def _get_realisation(self):
        return get_object_or_404(
            Realisation.on_site, pk=self.kwargs["pk"], project=self.object
        )


class DepafiProjectPerimeterUpdateView(ProjectDetailBaseView):
    """Edit the plugin-specific perimeter of a project (DepafiProject profile)."""

    template_name = "plugin_mi_depafi/depafi_project_perimeter_update.html"
    http_method_names = ["get", "head", "options", "post"]

    def _get_profile(self):
        # The profile row is normally auto-created with the project (see
        # signals.create_depafi_project_on_project_created); get_or_create
        # covers projects predating the plugin activation.
        profile, _ = DepafiProject.objects.get_or_create(
            project=self.object, site=self.request.site
        )
        return profile

    def check_permissions(self):
        # Site staff automatically get project permissions, so no special case.
        has_perm_or_403(self.request.user, "projects.change_project", self.object)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.setdefault(
            "form", DepafiProjectPerimeterForm(instance=self._get_profile())
        )
        context["page_title"] = "Modifier le périmètre"
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.check_permissions()
        profile = self._get_profile()
        form = DepafiProjectPerimeterForm(request.POST, instance=profile)

        if form.is_valid():
            form.save()
            return redirect(reverse("projects-project-detail", args=[self.object.pk]))

        context = self.get_context_data(form=form)
        return self.render_to_response(context)


class RealisationReadBaseView(ProjectDetailBaseView):
    """Base for realisation read views, open to any logged-in user of the site.

    Realisations are meant to be shared across projects, so unlike the other
    project views these do not require the `view_project` permission
    (anonymous users are still redirected by LoginRequiredMixin).

    As in ProjectDetailBaseView, `self.object` is the project. Views whose URL
    only carries the realisation (`pk`, no `project_id`) resolve the project
    from it; the realisation is then available as `self.realisation`.
    """

    def check_permissions(self):
        # get_object already scopes the project to the current site, and the
        # realisation (if any) to its own site.
        pass

    def get_realisation_queryset(self):
        return Realisation.on_site.all()

    def get_object(self):
        if self.pk_url_kwarg not in self.kwargs:
            self.realisation = get_object_or_404(
                self.get_realisation_queryset(), pk=self.kwargs["pk"]
            )
            self.kwargs[self.pk_url_kwarg] = self.realisation.project_id
        # 404 if the project is no longer shared with the current site.
        return super().get_object()

    def can_manage_realisations(self):
        """Same rule as RealisationWriteMixin."""
        return has_perm(self.request.user, "projects.manage_documents", self.object)


class RealisationListView(RealisationReadBaseView):
    """Realisations of a project, readable by any logged-in user of the site.

    Drafts stay work-in-progress, with the same rule as RealisationDetailView:
    only their creator and those who may edit them see them.
    """

    template_name = "plugin_mi_depafi/realisation_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        can_manage = self.can_manage_realisations()
        base_qs = (
            Realisation.on_site.filter(project=self.object)
            .select_related("resource")
            .prefetch_related("photos", "documents")
            .annotate(
                like_count=Count("likes"),
                user_liked=Exists(
                    RealisationLike.objects.filter(
                        realisation=OuterRef("pk"),
                        user=self.request.user,
                    )
                ),
            )
            .order_by("-created_at")
        )
        if not can_manage:
            base_qs = base_qs.filter(
                Q(status=Realisation.PUBLISHED) | Q(created_by=user)
            )
        context["can_manage_realisations"] = can_manage
        context["draft_realisations"] = base_qs.filter(status=Realisation.DRAFT)
        context["published_realisations"] = base_qs.filter(status=Realisation.PUBLISHED)
        context["realisations"] = base_qs
        return context


class RealisationCreateView(RealisationWriteMixin, ProjectDetailBaseView):
    template_name = "plugin_mi_depafi/realisation_create_update.html"
    http_method_names = ["get", "head", "options", "post"]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        initial = {}
        if resource_id := self.request.GET.get("resource_id"):
            initial["resource"] = resource_id
        context.setdefault("form", RealisationForm(initial=initial))
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.check_permissions()
        form = RealisationForm(request.POST)

        if form.is_valid():
            realisation = form.save(commit=False)
            realisation.project = self.object
            realisation.site = request.site
            realisation.created_by = request.user
            new_status = form.cleaned_data.get("status") or Realisation.DRAFT
            realisation.status = new_status
            realisation.save()

            for order, image in enumerate(request.FILES.getlist("photos")):
                RealisationPhoto.objects.create(
                    realisation=realisation,
                    image=image,
                    order=order,
                )

            for order, document in enumerate(request.FILES.getlist("documents")):
                RealisationDocument.objects.create(
                    realisation=realisation,
                    file=document,
                    order=order,
                )

            notify_if_published(realisation, None, request.user)

            return redirect(
                reverse(
                    "plugin_mi_depafi:realisation-list",
                    kwargs={"project_id": self.object.pk},
                )
            )

        context = self.get_context_data(form=form)
        return self.render_to_response(context)


class RealisationUpdateView(RealisationWriteMixin, ProjectDetailBaseView):
    template_name = "plugin_mi_depafi/realisation_create_update.html"
    http_method_names = ["get", "head", "options", "post"]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        realisation = self._get_realisation()
        context.setdefault("form", RealisationForm(instance=realisation))
        context["realisation"] = realisation
        context["page_title"] = "Modifier la réalisation"
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.check_permissions()
        realisation = self._get_realisation()
        form = RealisationForm(request.POST, instance=realisation)

        if form.is_valid():
            old_status = realisation.status
            realisation = form.save(commit=False)
            new_status = form.cleaned_data.get("status") or Realisation.DRAFT
            realisation.status = new_status
            realisation.save()

            delete_ids = request.POST.getlist("delete_photos")
            if delete_ids:
                RealisationPhoto.objects.filter(
                    realisation=realisation, pk__in=delete_ids
                ).delete()

            existing_count = realisation.photos.count()
            for order, image in enumerate(
                request.FILES.getlist("photos"), start=existing_count
            ):
                RealisationPhoto.objects.create(
                    realisation=realisation,
                    image=image,
                    order=order,
                )

            delete_doc_ids = request.POST.getlist("delete_documents")
            if delete_doc_ids:
                RealisationDocument.objects.filter(
                    realisation=realisation, pk__in=delete_doc_ids
                ).delete()

            existing_doc_count = realisation.documents.count()
            for order, document in enumerate(
                request.FILES.getlist("documents"), start=existing_doc_count
            ):
                RealisationDocument.objects.create(
                    realisation=realisation,
                    file=document,
                    order=order,
                )

            notify_if_published(realisation, old_status, request.user)

            return redirect(
                reverse(
                    "plugin_mi_depafi:realisation-list",
                    kwargs={"project_id": self.object.pk},
                )
            )

        context = self.get_context_data(form=form)
        return self.render_to_response(context)


class RealisationPublishView(RealisationWriteMixin, ProjectDetailBaseView):
    """Two-click publication of a draft from the realisation list with a confirmation modal."""

    http_method_names = ["get", "post"]

    # LA PARTIE GET EST UNE COPIE DE LA CLASSE DELETEVIEW CI_DESSOUS A CONFIRMER BY GLIB

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.check_permissions()
        return render(
            request,
            "plugin_mi_depafi/fragments/realisation_publish_confirm.html",
            {"realisation": self._get_realisation()},
        )

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.check_permissions()
        realisation = self._get_realisation()
        if not realisation.ready_to_publish:
            return render(
                request,
                "plugin_mi_depafi/fragments/realisation_publish_confirm.html",
                {"realisation": realisation},
            )
        old_status = realisation.status
        if old_status != Realisation.PUBLISHED:
            realisation.status = Realisation.PUBLISHED
            realisation.save(update_fields=["status", "updated_at"])
            notify_if_published(realisation, old_status, request.user)
        return redirect(
            reverse(
                "plugin_mi_depafi:realisation-list",
                kwargs={"project_id": self.object.pk},
            )
        )


class RealisationDeleteView(RealisationWriteMixin, ProjectDetailBaseView):
    http_method_names = ["get", "post"]

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.check_permissions()
        return render(
            request,
            "plugin_mi_depafi/fragments/realisation_delete_confirm.html",
            {"realisation": self._get_realisation()},
        )

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.check_permissions()
        realisation = self._get_realisation()
        realisation_deleted.send(
            sender=Realisation,
            realisation=realisation,
            deleted_by=request.user,
        )
        realisation.delete()
        return redirect(
            reverse(
                "plugin_mi_depafi:realisation-list",
                kwargs={"project_id": self.object.pk},
            )
        )


class RealisationLikeToggleView(RealisationReadBaseView):
    http_method_names = ["post"]

    def get_realisation_queryset(self):
        return Realisation.on_site.filter(status=Realisation.PUBLISHED)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.check_permissions()
        realisation = self.realisation
        like, created = RealisationLike.objects.get_or_create(
            realisation=realisation, user=request.user
        )
        if not created:
            like.delete()
            user_liked = False
        else:
            user_liked = True
        return render(
            request,
            "plugin_mi_depafi/fragments/realisation_like_button.html",
            {
                "realisation": realisation,
                "user_liked": user_liked,
                "like_count": realisation.likes.count(),
            },
        )


class RealisationDetailView(RealisationReadBaseView):
    template_name = "plugin_mi_depafi/realisation_detail.html"

    def get_realisation_queryset(self):
        return Realisation.on_site.select_related(
            "resource", "project"
        ).prefetch_related("photos", "documents")

    def check_permissions(self):
        # Published realisations are visible to any logged-in user, but drafts
        # are work-in-progress: only their creator and those who may edit them
        # (see RealisationWriteMixin) can read them.
        realisation = self.realisation
        if (
            realisation.status != Realisation.PUBLISHED
            and realisation.created_by_id != self.request.user.pk
            and not self.can_manage_realisations()
        ):
            raise Http404

    def get_context_data(self, **kwargs):
        # This is a modal fragment opened from many pages (browse, CRM,
        # resource sidebar): skip the project page context, which is heavy
        # and marks the project notifications as seen.
        realisation = self.realisation
        return {
            "project": self.object,
            "realisation": realisation,
            "photos_data": [
                {"id": photo.pk, "url": photo.image.url}
                for photo in realisation.photos.all()
            ],
        }


class RealisationPickProjectView(LoginRequiredMixin, View):
    def get(self, request, resource_id):
        resource = get_object_or_404(Resource.on_site, pk=resource_id)
        projects = (
            Project.on_site.filter(members=request.user)
            .select_related("commune")
            .order_by("name")
        )
        return render(
            request,
            "plugin_mi_depafi/fragments/realisation_project_picker.html",
            {"resource": resource, "projects": projects},
        )


class RealisationBrowseView(LoginRequiredMixin, TemplateView):
    """Browse realisations as a table or a map."""

    template_name = "plugin_mi_depafi/realisation_browse.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        regions = Region.objects.prefetch_related("departments").order_by("name")
        # Filter options come from the filterset. String values: the select
        # templates compare them to request.GET values.
        fields = RealisationFilter(request=self.request).form.fields
        ctx["perimeter"] = fields["perimeter"].choices
        ctx["categories"] = [
            (str(value), label) for value, label in fields["category"].choices
        ]
        ctx["regions"] = list(RegionSerializer(regions, many=True).data)
        return ctx


class CrmRealisationMixin(UserPassesTestMixin):
    """Site scoping, CRM permission check and filtering shared by the CRM views.

    Anonymous users are redirected to the login page, authenticated users
    without the `use_crm` permission get a 403.
    """

    filterset_class = CrmRealisationFilter
    permission_denied_message = "L'information demandée n'est pas disponible"

    def test_func(self):
        return has_perm(self.request.user, "use_crm", self.request.site)

    def get_queryset(self):
        return (
            Realisation.on_site.filter(project__project_sites__site=self.request.site)
            .select_related("resource__category", "project__commune")
            .annotate(like_count=Count("likes", distinct=True))
            .order_by("-created_at")
            .distinct()
        )


class CrmRealisationListView(CrmRealisationMixin, FilterView):
    """CRM-side list of all Realisations across the site."""

    template_name = "plugin_mi_depafi/crm_realisation_list.html"
    context_object_name = "realisations"
    paginate_by = 25

    sort_options = [
        ("-created_at", "Date de création (plus récent en premier)"),
        ("created_at", "Date de création (plus ancien en premier)"),
        ("-date", "Date de réalisation (plus récent en premier)"),
        ("date", "Date de réalisation (plus ancien en premier)"),
        ("-like_count", "Nombre de likes (plus aimé en premier)"),
        ("like_count", "Nombre de likes (moins aimé en premier)"),
    ]
    default_sort = "-created_at"

    status_options = [
        ("draft", "Brouillon"),
        ("published", "Publié"),
    ]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        selected_departments = []
        more_filters_active = False
        display_reset_filter_option = False
        if self.filterset.is_valid():
            cleaned_data = self.filterset.form.cleaned_data
            departments = cleaned_data.get("departments") or []
            selected_departments = [department.code for department in departments]
            # Expand filter section in template min one is already in use
            more_filters_active = bool(
                cleaned_data.get("perimeter")
                or cleaned_data.get("status")
                or selected_departments
            )

            ordering = cleaned_data.get("ordering") or [self.default_sort]
            display_reset_filter_option = bool(
                more_filters_active
                or cleaned_data.get("q")
                or ordering != [self.default_sort]
            )
        context["selected_departments"] = selected_departments
        context["more_filters_active"] = more_filters_active
        context["display_reset_filter_option"] = display_reset_filter_option
        context["perimeter"] = self.filterset.form.fields["perimeter"].choices
        context["sort_options"] = self.sort_options
        context["default_sort"] = self.default_sort
        context["status_options"] = self.status_options
        return context


class CrmRealisationCsvView(CrmRealisationMixin, BaseFilterView):
    """CSV export of the CRM list, honouring the same filters."""

    def render_to_response(self, context):
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="realisations.csv"'
        response.write("﻿")  # BOM for Excel

        writer = csv.writer(response)
        writer.writerow(
            ["Intitulé", "Catégorie", "Nom du site", "Localisation", "Date", "Statut"]
        )

        status_labels = dict(Realisation.STATUS_CHOICES)
        for r in self.object_list:
            commune = r.project.commune
            localisation = f"{commune.name} ({commune.postal})" if commune else ""
            writer.writerow(
                [
                    r.resource.title,
                    r.resource.category.name if r.resource.category else "",
                    r.project.name,
                    localisation,
                    r.created_at.strftime("%d/%m/%Y"),
                    status_labels.get(r.status, r.status),
                ]
            )

        return response


class RealisationsByResourceView(LoginRequiredMixin, ListView):
    template_name = "plugin_mi_depafi/realisations_by_resource.html"
    context_object_name = "realisations"
    paginate_by = 20

    def get_queryset(self):
        self.resource = get_object_or_404(
            Resource.on_site, pk=self.kwargs["resource_id"]
        )

        return (
            Realisation.on_site.filter(
                resource=self.resource,
                status=Realisation.PUBLISHED,
                project__project_sites__site=self.request.site,
            )
            .select_related("project__commune__department")
            .prefetch_related("photos")
            .annotate(like_count=Count("likes"))
            .order_by("-created_at")
            .distinct()
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["resource"] = self.resource
        return context
