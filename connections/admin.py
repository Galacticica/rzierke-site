"""
File: admin.py
Project: rzierke-site
Created Date: 2026-05-25
Author: Reagan Zierke
Email: reaganzierke@gmail.com
-----
Last Modified: 2026-05-25
Modified By: Reagan Zierke
-----
Description: Admin registrations for the connections app.
"""

import itertools
from urllib.parse import urlencode

from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.db import transaction
from django import forms
from django.contrib.staticfiles import finders
from django.db.models import Count, Q
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path
from django.templatetags.static import static
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.conf import settings
from unfold.admin import ModelAdmin, TabularInline

from . import tmdb
from .forms import WatchEntryAdminForm
from .models import (
	AlterEgo, Character, Movie, Relationship, Team, TeamMembership, Earth, BulkAddConfig,
	WatchCollection, WatchEntry, WatchOrderConfig, WatchProgress, WatchTrack, renormalize_track,
)
from .watch_order_service import WatchOrderService


class OrderedChoiceAdminMixin:
	"""Keep relation selectors in a predictable story order."""

	character_ordering = ("movie_introduced__release_date", "phase_introduced", "name")
	movie_ordering = ("release_date", "title")
	earth_ordering = ("number",)
	no_first_appearance_label = "No first appearance"

	def _grouped_character_choices(self, queryset):
		grouped_choices = []
		current_group_label = None
		current_group_choices = []

		for character in queryset.select_related("movie_introduced"):
			movie = character.movie_introduced
			group_label = movie.title if movie else self.no_first_appearance_label
			if group_label != current_group_label:
				if current_group_label is not None:
					grouped_choices.append((current_group_label, current_group_choices))
				current_group_label = group_label
				current_group_choices = []
			current_group_choices.append((character.pk, str(character)))

		if current_group_label is not None:
			grouped_choices.append((current_group_label, current_group_choices))

		return grouped_choices

	def formfield_for_foreignkey(self, db_field, request, **kwargs):
		remote_model = getattr(db_field.remote_field, "model", None)
		if remote_model is Character:
			kwargs["queryset"] = Character.objects.order_by(*self.character_ordering)
		elif remote_model is Movie:
			kwargs["queryset"] = Movie.objects.order_by(*self.movie_ordering)
		elif remote_model is Earth:
			kwargs["queryset"] = Earth.objects.order_by(*self.earth_ordering)
		form_field = super().formfield_for_foreignkey(db_field, request, **kwargs)
		if remote_model is Character:
			form_field.choices = self._grouped_character_choices(form_field.queryset)
		return form_field

	def formfield_for_manytomany(self, db_field, request, **kwargs):
		remote_model = getattr(db_field.remote_field, "model", None)
		if remote_model is Character:
			kwargs["queryset"] = Character.objects.order_by(*self.character_ordering)
		elif remote_model is Movie:
			kwargs["queryset"] = Movie.objects.order_by(*self.movie_ordering)
		form_field = super().formfield_for_manytomany(db_field, request, **kwargs)
		if remote_model is Character:
			form_field.choices = self._grouped_character_choices(form_field.queryset)
		return form_field


class GroupedCheckboxSelectMultiple(forms.CheckboxSelectMultiple):
	template_name = "connections/widgets/grouped_checkbox_select.html"


class SearchableMovieSelect(forms.Select):
	template_name = "connections/widgets/searchable_movie_select.html"

	class Media:
		css = {"all": ("connections/movie_search_select.css",)}
		js = ("connections/movie_search_select.js",)


class SearchableRelationshipCharacterSelect(forms.Select):
	template_name = "connections/widgets/searchable_relationship_character_select.html"

	class Media:
		css = {"all": ("connections/relationship_character_search_select.css",)}
		js = ("connections/relationship_character_search_select.js",)


class CharacterAdminForm(forms.ModelForm):
	movie_introduced = forms.ModelChoiceField(
		queryset=Movie.objects.order_by("release_date", "title"),
		required=False,
		widget=SearchableMovieSelect(),
		label="First appearance movie",
	)
	movies = forms.ModelMultipleChoiceField(
		queryset=Movie.objects.order_by("release_date", "title"),
		required=False,
		widget=GroupedCheckboxSelectMultiple(attrs={"class": "character-movies-grouped-select"}),
		label="Movies",
		help_text="Select every movie this character appears in.",
	)

	class Meta:
		model = Character
		fields = (
			"name",
			"phase_introduced",
			"movie_introduced",
			"alignment",
			"status",
			"earth_number",
			"photo_path",
			"movies",
		)

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		if self.instance.pk:
			self.fields["movies"].initial = self.instance.movies.all()


class RelationshipAdminForm(forms.ModelForm):
	direction = forms.ChoiceField(
		choices=(
			("forward", "Character 1 -> Character 2"),
			("reverse", "Character 2 -> Character 1"),
		),
		initial="forward",
		help_text="Choose which character should be treated as the source for directional relationships.",
	)

	class Meta:
		model = Relationship
		fields = (
			"character1",
			"character2",
			"relationship_type",
			"directional",
			"direction",
			"notes",
		)

	def clean(self):
		cleaned_data = super().clean()
		character1 = cleaned_data.get("character1")
		character2 = cleaned_data.get("character2")
		if character1 and character2 and character1 == character2:
			raise forms.ValidationError("A character can't be related to themself.")
		return cleaned_data

	def save(self, commit=True):
		relationship = super().save(commit=False)
		if self.cleaned_data.get("direction") == "reverse":
			relationship.character1, relationship.character2 = relationship.character2, relationship.character1
		if commit:
			relationship.save()
			self.save_m2m()
		return relationship


class CliqueCharacterSelectMultiple(forms.CheckboxSelectMultiple):
	"""Movie-grouped multi-select used by the clique bulk-add page.

	Renders the same grouped checkbox layout as ``GroupedCheckboxSelectMultiple``
	but emits extra DOM hooks (per-option ``data-value``/``data-label``, per-group
	``data-group-label`` and a ``data-variants-group`` marker) so the page-level
	movie filter and Variants surfacing can be driven from a single shared script.
	"""

	template_name = "connections/widgets/clique_character_select.html"
	team_labels = {}
	deceased_ids = frozenset()

	def optgroups(self, name, value, attrs=None):
		groups = super().optgroups(name, value, attrs)
		for _, options, _ in groups:
			for option in options:
				option["team_label"] = self.team_labels.get(str(option["value"]), "Other")
				if str(option["value"]) in self.deceased_ids:
					option["label"] = f'{option["label"]} †'
			options.sort(key=lambda option: (option["team_label"] == "Other", option["team_label"].casefold()))
		return groups


class CliqueRelationshipForm(forms.Form):
	"""One movie-grouped character multi-select per relationship type."""

	def __init__(self, *args, grouped_choices=None, team_labels=None, deceased_ids=None, **kwargs):
		super().__init__(*args, **kwargs)
		grouped_choices = grouped_choices or []
		for value, label in Relationship.RELATIONSHIP_CHOICES:
			field = forms.MultipleChoiceField(
				required=False,
				label=label,
				widget=CliqueCharacterSelectMultiple(),
			)
			field.widget.team_labels = team_labels or {}
			field.widget.deceased_ids = deceased_ids or frozenset()
			field.choices = grouped_choices
			field.widget.choices = grouped_choices
			self.fields[f"clique_{value}"] = field


class AlterEgoInline(TabularInline):
	"""Editable alter egos on the Character admin page."""
	model = AlterEgo
	extra = 0


class TeamMembershipInline(TabularInline):
	"""Editable team memberships on the Character admin page."""
	model = TeamMembership
	extra = 0


class CharacterBulkUpdateForm(forms.Form):
	status = forms.ChoiceField(choices=[("", "Leave unchanged"), *Character.STATUS_CHOICES], required=False)
	alignment = forms.ChoiceField(choices=[("", "Leave unchanged"), *Character.ALIGNMENT_CHOICES], required=False)
	earth_number = forms.ModelChoiceField(queryset=Earth.objects.order_by("number"), required=False, empty_label="Leave unchanged")
	phase_introduced = forms.IntegerField(required=False)
	movie_introduced = forms.ModelChoiceField(queryset=Movie.objects.order_by("release_date", "title"), required=False, empty_label="Leave unchanged", label="First appearance movie")
	movies = forms.ModelMultipleChoiceField(queryset=Movie.objects.order_by("release_date", "title"), required=False, label="Add to movies", help_text="Existing movie appearances are kept.")

	def clean(self):
		data = super().clean()
		has_changes = any(data.get(field) for field in ("status", "alignment", "earth_number", "movie_introduced", "movies")) or data.get("phase_introduced") is not None
		if not self.errors and not has_changes:
			raise forms.ValidationError("Choose at least one attribute to update or movie to add.")
		return data


class CharacterTeamFilter(admin.SimpleListFilter):
	title = "team membership"
	parameter_name = "team_membership"

	def lookups(self, request, model_admin):
		return [(f"{team.pk}:{current}", f"{team.name} ({label})")
			for team in Team.objects.order_by("name", "pk")
			for current, label in ((1, "current"), (0, "former"))]

	def queryset(self, request, queryset):
		if self.value():
			try:
				team_id, current = self.value().split(":")
				team_id = int(team_id)
				if current not in ("0", "1"):
					return queryset.none()
			except (ValueError, TypeError):
				return queryset.none()
			return queryset.filter(team_memberships__team_id=team_id, team_memberships__is_current_member=current == "1").distinct()
		return queryset


@admin.register(Character)
class CharacterAdmin(OrderedChoiceAdminMixin, ModelAdmin):
	"""Admin configuration for Character."""
	form = CharacterAdminForm
	list_display = ("name", "phase_introduced", "earth_number", "alignment", "status")
	search_fields = ("name", "alter_egos__name")
	list_filter = ("alignment", "status", "phase_introduced", "earth_number", "team_memberships__team", CharacterTeamFilter, "movies", "movie_introduced")
	list_select_related = ("earth_number",)
	actions = ["bulk_update_characters"]
	inlines = [AlterEgoInline, TeamMembershipInline]

	@admin.action(description="Update attributes / add movies for selected characters", permissions=["change"])
	def bulk_update_characters(self, request, queryset):
		form = CharacterBulkUpdateForm(request.POST if "apply" in request.POST else None)
		if "apply" in request.POST and form.is_valid():
			updates = {field: form.cleaned_data[field] for field in ("status", "alignment", "earth_number", "phase_introduced", "movie_introduced") if form.cleaned_data[field] is not None and form.cleaned_data[field] != ""}
			movies = list(form.cleaned_data["movies"])
			with transaction.atomic():
				characters = list(queryset)
				for character in characters:
					for field, value in updates.items():
						setattr(character, field, value)
					if updates:
						character.save(update_fields=list(updates))
					character.movies.add(*movies)
					self.log_change(request, character, "Bulk update: " + ", ".join([*updates, *(["movie appearances added"] if movies else [])]))
			self.message_user(request, f"Updated {len(characters)} characters.", messages.SUCCESS)
			return None
		return TemplateResponse(request, "connections/admin/bulk_update_characters.html", {
			**self.admin_site.each_context(request), "title": "Bulk update characters",
			"opts": self.model._meta, "form": form, "characters": queryset,
			"action_checkbox_name": ACTION_CHECKBOX_NAME,
			"select_across": request.POST.get("select_across", "0"),
		})

	def save_related(self, request, form, formsets, change):
		super().save_related(request, form, formsets, change)
		form.instance.movies.set(form.cleaned_data.get("movies", []))


@admin.register(AlterEgo)
class AlterEgoAdmin(ModelAdmin):
	"""Admin configuration for AlterEgo."""
	list_display = ("name", "character")
	search_fields = ("name", "character__name")


@admin.register(Team)
class TeamAdmin(ModelAdmin):
	"""Admin configuration for Team."""
	list_display = ("name",)
	search_fields = ("name",)


@admin.register(TeamMembership)
class TeamMembershipAdmin(ModelAdmin):
	"""Admin configuration for TeamMembership."""
	list_display = ("character", "team", "is_current_member")
	list_filter = ("is_current_member", "team")
	search_fields = ("character__name", "team__name")


@admin.register(Movie)
class MovieAdmin(OrderedChoiceAdminMixin, ModelAdmin):
	"""Admin configuration for Movie."""
	list_display = ("title", "release_date")
	search_fields = ("title",)
	# Autocomplete results are paginated, so an unordered queryset can repeat or
	# drop rows between pages.
	ordering = ("release_date", "title")

	def formfield_for_manytomany(self, db_field, request, **kwargs):
		form_field = super().formfield_for_manytomany(db_field, request, **kwargs)
		if db_field.name == "characters":
			form_field.widget = GroupedCheckboxSelectMultiple(
				attrs={
					"class": "movie-characters-grouped-select",
				}
			)
			form_field.widget.choices = form_field.choices
		return form_field


@admin.register(Relationship)
class RelationshipAdmin(OrderedChoiceAdminMixin, ModelAdmin):
	"""Admin configuration for Relationship."""
	form = RelationshipAdminForm
	change_list_template = "connections/admin/relationship_change_list.html"
	list_display = ("character1", "character2", "relationship_type", "directional", "weight")
	list_filter = ("relationship_type", "directional")
	search_fields = ("character1__name", "character2__name", "notes")

	def _relationship_character_label(self, character):
		earth = character.earth_number.number if character.earth_number else None
		aliases = [alter_ego.name for alter_ego in character.alter_egos.all() if alter_ego.name]
		label = character.name
		if aliases:
			label = f"{label} — {', '.join(aliases)}"
		if earth:
			label = f"{label} ({earth})"
		return label

	def _relationship_character_choices(self, queryset):
		grouped_choices = {}

		for character in queryset.select_related("earth_number", "movie_introduced").prefetch_related("movies", "alter_egos"):
			related_movies = list(character.movies.all())
			if character.movie_introduced and character.movie_introduced not in related_movies:
				related_movies.append(character.movie_introduced)

			if not related_movies:
				group = grouped_choices.setdefault(
					None,
					{
						"movie": None,
						"label": "No Movie Appearance",
						"choices": [],
					},
				)
				group["choices"].append((character.pk, self._relationship_character_label(character)))
				continue

			seen_movie_ids = set()
			for movie in sorted(related_movies, key=lambda item: (item.release_date, item.title)):
				if movie.pk in seen_movie_ids:
					continue
				seen_movie_ids.add(movie.pk)
				group = grouped_choices.setdefault(
					movie.pk,
					{
						"movie": movie,
						"label": movie.title,
						"choices": [],
					},
				)
				group["choices"].append((character.pk, self._relationship_character_label(character)))

		sorted_groups = sorted(
			grouped_choices.values(),
			key=lambda group: (
				group["movie"] is None,
				group["movie"].release_date if group["movie"] is not None else None,
				group["movie"].title if group["movie"] is not None else group["label"],
			),
		)
		return [(group["label"], group["choices"]) for group in sorted_groups]

	def formfield_for_foreignkey(self, db_field, request, **kwargs):
		remote_model = getattr(db_field.remote_field, "model", None)
		if remote_model is Character:
			kwargs["queryset"] = Character.objects.select_related("earth_number", "movie_introduced").prefetch_related("movies").order_by(
				"earth_number__number",
				"name",
			)
			form_field = super(OrderedChoiceAdminMixin, self).formfield_for_foreignkey(db_field, request, **kwargs)
			form_field.choices = self._relationship_character_choices(form_field.queryset)
			form_field.widget = SearchableRelationshipCharacterSelect()
			form_field.widget.choices = form_field.choices
			return form_field
		return super().formfield_for_foreignkey(db_field, request, **kwargs)

	def _relationship_adjacency(self):
		"""Map each character to the characters it already has any relationship with.

		Relationships are treated as undirected here so a target is hidden from a
		source regardless of which side it was stored on.
		"""
		adjacency = {}
		for char1_id, char2_id in Relationship.objects.values_list("character1_id", "character2_id"):
			adjacency.setdefault(char1_id, set()).add(char2_id)
			adjacency.setdefault(char2_id, set()).add(char1_id)
		return {character_id: sorted(related) for character_id, related in adjacency.items()}

	def _movie_variant_data(self):
		"""Compute variant relationships used by the bulk picker's Variants section.

		A "variant" is a different character that shares a name or an alias with a
		given character (e.g. the same hero on another earth). Returns a tuple of
		(variant_adjacency, movie_members, variant_options):

		- variant_adjacency: {character_id: [variant_character_id, ...]} — the
		  variants of each character. Drives the target picker: once a source is
		  chosen, its variants are surfaced even when a movie filter hides them.
		- movie_members: {movie_title: [character_id, ...]} — used to avoid showing
		  a variant in the Variants section when it is already in the filtered movie.
		- variant_options: [(character_id, label), ...] — the de-duplicated union of
		  every character that is some character's variant, rendered once per picker.
		"""
		characters = list(
			Character.objects.select_related("earth_number", "movie_introduced")
			.prefetch_related("alter_egos", "movies")
		)

		# Identity tokens (name + aliases) per character, and a reverse index.
		tokens_by_character = {}
		characters_by_token = {}
		characters_by_id = {}
		for character in characters:
			characters_by_id[character.pk] = character
			tokens = set()
			if character.name:
				tokens.add(character.name.strip().lower())
			for alter_ego in character.alter_egos.all():
				if alter_ego.name:
					tokens.add(alter_ego.name.strip().lower())
			tokens_by_character[character.pk] = tokens
			for token in tokens:
				characters_by_token.setdefault(token, set()).add(character.pk)

		# Characters sharing any token with the given character (excluding itself).
		variant_adjacency = {}
		variant_union = set()
		for character in characters:
			related = set()
			for token in tokens_by_character[character.pk]:
				related |= characters_by_token.get(token, set())
			related.discard(character.pk)
			if related:
				variant_adjacency[character.pk] = sorted(related)
				variant_union |= related

		# Which characters belong to each movie (matching the picker's grouping).
		members_by_movie = {}
		for character in characters:
			titles = {movie.title for movie in character.movies.all()}
			if character.movie_introduced:
				titles.add(character.movie_introduced.title)
			for title in titles:
				members_by_movie.setdefault(title, set()).add(character.pk)
		movie_members = {title: sorted(members) for title, members in members_by_movie.items()}

		variant_options = [
			(pk, self._relationship_character_label(characters_by_id[pk]))
			for pk in sorted(
				variant_union,
				key=lambda pk: (
					characters_by_id[pk].earth_number.number if characters_by_id[pk].earth_number else "",
					characters_by_id[pk].name,
				),
			)
		]
		return variant_adjacency, movie_members, variant_options

	change_form_template = "connections/admin/relationship_change_form.html"

	def add_view(self, request, form_url="", extra_context=None):
		extra_context = extra_context or {}
		extra_context["relationship_adjacency"] = self._relationship_adjacency()
		return super().add_view(request, form_url, extra_context)

	def change_view(self, request, object_id, form_url="", extra_context=None):
		extra_context = extra_context or {}
		extra_context["relationship_adjacency"] = self._relationship_adjacency()
		return super().change_view(request, object_id, form_url, extra_context)

	def get_urls(self):
		urls = super().get_urls()
		custom_urls = [
			path(
				"bulk-add/",
				self.admin_site.admin_view(self.bulk_add_view),
				name="connections_relationship_bulk_add",
			),
			path(
				"clique-add/",
				self.admin_site.admin_view(self.clique_add_view),
				name="connections_relationship_clique_add",
			),
			path(
				"bulk-delete/",
				self.admin_site.admin_view(self.bulk_delete_view),
				name="connections_relationship_bulk_delete",
			),
		]
		return custom_urls + urls

	def bulk_add_view(self, request):
		queryset = (
			Character.objects.select_related("earth_number", "movie_introduced")
			.prefetch_related("movies")
			.order_by("earth_number__number", "name")
		)
		character_choices = self._relationship_character_choices(queryset)
		created_count = 0

		if request.method == "POST":
			source_id = request.POST.get("source_character", "").strip()
			if not source_id:
				messages.error(request, "Please select a source character.")
			else:
				try:
					source_character = Character.objects.get(pk=source_id)
				except Character.DoesNotExist:
					messages.error(request, "Selected source character does not exist.")
					source_character = None

				if source_character:
					row_indices = sorted({
						int(key.split("-")[1])
						for key in request.POST
						if key.startswith("rows-") and key.endswith("-character2") and key.split("-")[1].isdigit()
					})

					for idx in row_indices:
						char2_id = request.POST.get(f"rows-{idx}-character2", "").strip()
						rel_type = request.POST.get(f"rows-{idx}-relationship_type", "").strip()
						directional = bool(request.POST.get(f"rows-{idx}-directional"))
						direction = request.POST.get(f"rows-{idx}-direction", "forward")
						notes = request.POST.get(f"rows-{idx}-notes", "").strip()

						if not char2_id or not rel_type:
							continue

						try:
							char2 = Character.objects.get(pk=char2_id)
						except Character.DoesNotExist:
							messages.error(request, f"Row {idx + 1}: target character not found.")
							continue

						if char2.pk == source_character.pk:
							messages.error(request, f"Row {idx + 1}: a character can't be related to themself.")
							continue

						char1, char2_final = source_character, char2
						if directional and direction == "reverse":
							char1, char2_final = char2, source_character

						try:
							_, created = Relationship.objects.get_or_create(
								character1=char1,
								character2=char2_final,
								relationship_type=rel_type,
								defaults={"directional": directional, "notes": notes},
							)
							if created:
								created_count += 1
							else:
								messages.warning(
									request,
									f"Already exists: {char1.name} ↔ {char2_final.name} ({rel_type})",
								)
						except Exception as e:
							messages.error(request, f"Row {idx + 1}: {e}")

			if created_count:
				messages.success(request, f"Created {created_count} relationship(s).")
				if "_save" in request.POST:
					return HttpResponseRedirect("../")
				# Default ("Save and add another"): start a fresh bulk add form,
				# keeping the movie filter applied if one was selected.
				movie_filter = request.POST.get("movie", "").strip()
				if movie_filter:
					return HttpResponseRedirect(f"{request.path}?{urlencode({'movie': movie_filter})}")
				return HttpResponseRedirect(request.path)

		selected_movie = request.POST.get("movie", "") if request.method == "POST" else request.GET.get("movie", "")
		variant_adjacency, movie_members, variant_options = self._movie_variant_data()

		# {character_id: "alias1 alias2 ..."} so the picker can match on aliases,
		# the same way the public graph search does.
		character_aliases = {}
		for character_id, alias_name in AlterEgo.objects.values_list("character_id", "name"):
			if alias_name:
				character_aliases.setdefault(str(character_id), []).append(alias_name)
		character_aliases = {cid: " ".join(names) for cid, names in character_aliases.items()}

		# Determine initial rows: prefer DB config, fallback to settings/env default.
		initial_rows = int(getattr(settings, "CONNECTIONS_BULK_ADD_DEFAULT_ROWS", 15))
		try:
			cfg = BulkAddConfig.objects.first()
			if cfg and cfg.default_rows:
				initial_rows = int(cfg.default_rows)
		except Exception:
			# If migrations haven't been run or DB unavailable, fall back to settings.
			pass

		context = {
			**self.admin_site.each_context(request),
			"title": "Bulk Add Relationships",
			"character_choices": character_choices,
			"relationship_choices": Relationship.RELATIONSHIP_CHOICES,
			"relationship_adjacency": self._relationship_adjacency(),
			"movie_choices": Movie.objects.order_by("release_date", "title"),
			"selected_movie": selected_movie,
			"variant_adjacency": variant_adjacency,
			"movie_members": movie_members,
			"variant_options": variant_options,
			"character_aliases": character_aliases,
			"opts": self.model._meta,
			"initial_rows": initial_rows,
			"app_label": self.model._meta.app_label,
		}
		return TemplateResponse(request, "connections/admin/bulk_add_relationships.html", context)

	def _character_aliases(self):
		"""{character_id (str): "alias1 alias2 ..."} so the picker can match aliases."""
		character_aliases = {}
		for character_id, alias_name in AlterEgo.objects.values_list("character_id", "name"):
			if alias_name:
				character_aliases.setdefault(str(character_id), []).append(alias_name)
		return {cid: " ".join(names) for cid, names in character_aliases.items()}

	def clique_add_view(self, request):
		queryset = (
			Character.objects.select_related("earth_number", "movie_introduced")
			.prefetch_related("movies")
			.order_by("earth_number__number", "name")
		)
		character_choices = self._relationship_character_choices(queryset)
		characters = list(queryset.prefetch_related("team_memberships__team"))
		deceased_ids = {str(character.pk) for character in characters if character.status == "Deceased"}
		team_members = {}
		for character in characters:
			for membership in character.team_memberships.all():
				team_members.setdefault(membership.team_id, set()).add(character.pk)
		team_labels = {}
		for character in characters:
			memberships = list(character.team_memberships.all())
			if memberships:
				primary = min(memberships, key=lambda membership: (
					-len(team_members[membership.team_id]), membership.team.name.casefold(), membership.team_id,
				))
				team_labels[str(character.pk)] = primary.team.name
		variant_adjacency, movie_members, variant_options = self._movie_variant_data()

		grouped_choices = list(character_choices)
		if variant_options:
			grouped_choices.append(("Variants", variant_options))

		created_count = 0
		skipped_count = 0

		if request.method == "POST":
			form = CliqueRelationshipForm(request.POST, grouped_choices=grouped_choices, team_labels=team_labels, deceased_ids=deceased_ids)
			mode = request.POST.get("mode", "clique")

			source_ids = []
			proceed = True
			if mode == "source":
				# One or more sources; legacy single field still accepted.
				raw_ids = request.POST.getlist("sources") or [request.POST.get("source_character", "")]
				source_ids = sorted({int(pk) for pk in raw_ids if str(pk).strip().isdigit()})
				existing_ids = set(
					Character.objects.filter(pk__in=source_ids).values_list("pk", flat=True)
				)
				source_ids = [pk for pk in source_ids if pk in existing_ids]
				if not source_ids:
					messages.error(request, "Please select at least one source character for source mode.")
					proceed = False

			if proceed and form.is_valid():
				for rel_type, _label in Relationship.RELATIONSHIP_CHOICES:
					selected_ids = sorted({
						int(pk) for pk in form.cleaned_data.get(f"clique_{rel_type}", []) if str(pk).isdigit()
					})
					if not selected_ids:
						continue

					# Order-independent record of pairs that already exist for this
					# type, so a pair stored either way (incl. by the per-row tool)
					# is treated as existing.
					existing = {
						frozenset((c1, c2))
						for c1, c2 in Relationship.objects.filter(
							relationship_type=rel_type
						).values_list("character1_id", "character2_id")
					}

					# Build (character1_id, character2_id, directional) tuples.
					pairs = []
					if mode == "source":
						directional = bool(request.POST.get(f"directional_{rel_type}"))
						direction = request.POST.get(f"direction_{rel_type}", "forward")
						source_set = set(source_ids)
						# Each source × each target — but never source↔source (sources
						# keep their own relationships independent of each other).
						for source_id in source_ids:
							for target_id in selected_ids:
								if target_id in source_set:
									continue
								if directional and direction == "reverse":
									pairs.append((target_id, source_id, True))
								elif directional:
									pairs.append((source_id, target_id, True))
								else:
									lo, hi = sorted((source_id, target_id))
									pairs.append((lo, hi, False))
					else:
						for lo, hi in itertools.combinations(selected_ids, 2):
							pairs.append((lo, hi, False))

					for char1_id, char2_id, directional in pairs:
						key = frozenset((char1_id, char2_id))
						if key in existing:
							skipped_count += 1
							continue
						_, created = Relationship.objects.get_or_create(
							character1_id=char1_id,
							character2_id=char2_id,
							relationship_type=rel_type,
							defaults={"directional": directional},
						)
						existing.add(key)
						if created:
							created_count += 1
						else:
							skipped_count += 1

				if created_count:
					messages.success(request, f"Created {created_count} relationship(s).")
				if skipped_count:
					messages.info(request, f"Skipped {skipped_count} that already existed.")
				if not created_count and not skipped_count:
					messages.warning(request, "Nothing selected — no relationships created.")

				if created_count:
					if "_save" in request.POST:
						return HttpResponseRedirect("../")
					# "Save and add more": keep the movie filter applied.
					movie_filter = request.POST.get("movie", "").strip()
					if movie_filter:
						return HttpResponseRedirect(f"{request.path}?{urlencode({'movie': movie_filter})}")
					return HttpResponseRedirect(request.path)
		else:
			form = CliqueRelationshipForm(grouped_choices=grouped_choices, team_labels=team_labels, deceased_ids=deceased_ids)

		selected_movie = request.POST.get("movie", "") if request.method == "POST" else request.GET.get("movie", "")

		type_fields = [
			(value, label, form[f"clique_{value}"])
			for value, label in Relationship.RELATIONSHIP_CHOICES
		]

		context = {
			**self.admin_site.each_context(request),
			"title": "Bulk Add Relationships by Type",
			"form": form,
			"type_fields": type_fields,
			"relationship_choices": Relationship.RELATIONSHIP_CHOICES,
			"character_choices": character_choices,
			"movie_choices": Movie.objects.order_by("release_date", "title"),
			"selected_movie": selected_movie,
			"variant_adjacency": variant_adjacency,
			"movie_members": movie_members,
			"character_aliases": self._character_aliases(),
			"relationship_adjacency": self._relationship_adjacency(),
			"opts": self.model._meta,
			"app_label": self.model._meta.app_label,
		}
		return TemplateResponse(request, "connections/admin/clique_add_relationships.html", context)

	def bulk_delete_view(self, request):
		character_id = (request.POST.get("character") or request.GET.get("character") or "").strip()
		selected_character = None
		if character_id:
			try:
				selected_character = Character.objects.select_related("earth_number").get(pk=character_id)
			except (Character.DoesNotExist, ValueError):
				messages.error(request, "Selected character does not exist.")
				selected_character = None

		if request.method == "POST" and selected_character:
			delete_ids = [pk for pk in request.POST.getlist("delete_ids") if pk.isdigit()]
			if not delete_ids:
				messages.warning(request, "No relationships selected to delete.")
			else:
				# Scope strictly to relationships involving the chosen character so a
				# tampered form can never delete unrelated rows.
				to_delete = Relationship.objects.filter(pk__in=delete_ids).filter(
					Q(character1=selected_character) | Q(character2=selected_character)
				)
				deleted_count = to_delete.count()
				to_delete.delete()
				if deleted_count:
					messages.success(
						request,
						f"Deleted {deleted_count} relationship(s) for {selected_character.name}.",
					)
				else:
					messages.warning(request, "Nothing deleted.")
			return HttpResponseRedirect(f"{request.path}?{urlencode({'character': selected_character.pk})}")

		relationships = []
		if selected_character:
			rels = (
				Relationship.objects.filter(
					Q(character1=selected_character) | Q(character2=selected_character)
				)
				.select_related(
					"character1", "character2",
					"character1__earth_number", "character2__earth_number",
				)
				.prefetch_related("character1__alter_egos", "character2__alter_egos")
				.order_by("relationship_type", "id")
			)
			for relationship in rels:
				outgoing = relationship.character1_id == selected_character.pk
				other = relationship.character2 if outgoing else relationship.character1
				relationships.append({
					"id": relationship.id,
					"type": relationship.relationship_type,
					"directional": relationship.directional,
					"outgoing": outgoing,
					"other_label": self._relationship_character_label(other),
				})

		character_choices = self._relationship_character_choices(
			Character.objects.select_related("earth_number", "movie_introduced")
			.prefetch_related("movies", "alter_egos")
			.order_by("earth_number__number", "name")
		)

		context = {
			**self.admin_site.each_context(request),
			"title": "Bulk Delete Relationships",
			"character_choices": character_choices,
			"selected_character": selected_character,
			"selected_character_id": str(selected_character.pk) if selected_character else "",
			"relationships": relationships,
			"opts": self.model._meta,
			"app_label": self.model._meta.app_label,
		}
		return TemplateResponse(request, "connections/admin/bulk_delete_relationships.html", context)


@admin.register(Earth)
class EarthAdmin(ModelAdmin):
	"""Admin configuration for Earth."""
	list_display = ("number",)
	search_fields = ("number",)


@admin.register(BulkAddConfig)
class BulkAddConfigAdmin(ModelAdmin):
	list_display = ("default_rows",)

	def has_add_permission(self, request):
		# Only allow a single config instance
		return not BulkAddConfig.objects.exists()


# --------------------------------------------------------------------------
# Watch order chart
# --------------------------------------------------------------------------


@admin.action(description="Renormalize positions in the selected columns")
def renormalize_positions(modeladmin, request, queryset):
	"""Spread a column's positions back out to 10, 20, 30... preserving order.

	Needed in two cases: after repeated inserts between the same two entries have
	used up the decimal places between them, and once after pointing one track's
	'continues from' at another, to merge their two independent numberings into
	one sequence that can interleave.
	"""
	if queryset.model is WatchEntry:
		tracks = WatchTrack.objects.filter(pk__in=queryset.values_list("track_id", flat=True))
	else:
		tracks = queryset

	renumbered = 0
	for track in tracks:
		renumbered += renormalize_track(track)

	# renormalize_track uses bulk_update, which does not fire post_save.
	WatchOrderService.invalidate_cache()
	messages.success(request, f"Renormalized {renumbered} entr(ies) across {len(tracks)} track(s).")


@admin.register(WatchTrack)
class WatchTrackAdmin(ModelAdmin):
	"""A lane in the watch-order chart."""

	list_display = ("name", "slug", "lane_order", "continues_from", "entry_count", "swatch", "is_active")
	list_editable = ("lane_order", "is_active")
	prepopulated_fields = {"slug": ("name",)}
	ordering = ("lane_order", "name")
	actions = [renormalize_positions]

	fieldsets = (
		(None, {"fields": ("name", "slug", "color", "is_active")}),
		("Column", {
			"fields": ("lane_order", "continues_from"),
			"description": "Lane order places the column left to right. 'Continues from' stacks this "
			               "track underneath another in the same column instead - for two halves of "
			               "one storyline, like Multiverse Saga after Infinity Saga.",
		}),
	)

	def get_queryset(self, request):
		return super().get_queryset(request).annotate(_entry_count=Count("entries"))

	@admin.display(description="Entries", ordering="_entry_count")
	def entry_count(self, track):
		return track._entry_count

	@admin.display(description="Color")
	def swatch(self, track):
		return format_html(
			'<span style="display:inline-block;width:1.25rem;height:1.25rem;border-radius:0.25rem;'
			'border:1px solid rgba(0,0,0,.2);background:{}"></span>',
			track.color,
		)


def _run_tmdb_lookup(request, queryset, overwrite):
	if not tmdb.is_configured():
		messages.error(
			request, "Lookups are disabled: add TMDB_API_KEY to your .env (or Fly secrets)."
		)
		return

	updated, failed = 0, []
	for entry in queryset:
		try:
			if tmdb.apply_to_entry(entry, overwrite=overwrite):
				updated += 1
		except tmdb.TMDBError as error:
			failed.append(f"{entry.title} ({error})")

	if updated:
		WatchOrderService.invalidate_cache()
		messages.success(request, f"Updated {updated} entr(ies) from TMDB.")
	if failed:
		messages.warning(request, "Could not look up: " + "; ".join(failed))
	if not updated and not failed:
		messages.info(
			request,
			"Nothing changed - those entries already have their metadata. To replace values that "
			"are already set, use 'Re-fetch from TMDB (replace existing values)'.",
		)


@admin.action(description="Fetch missing metadata from TMDB")
def fetch_tmdb_metadata(modeladmin, request, queryset):
	"""Fill only the blank year/runtime/episode counts on the selected entries."""
	_run_tmdb_lookup(request, queryset, overwrite=False)


@admin.action(description="Re-fetch from TMDB (replace existing values)")
def refetch_tmdb_metadata(modeladmin, request, queryset):
	"""Overwrite year/runtime/episode counts, even where they are already set.

	This is what makes correcting a wrong match work: fixing tmdb_id alone does
	nothing if the bad values are already in place, because the normal action
	only touches blanks.
	"""
	_run_tmdb_lookup(request, queryset, overwrite=True)


@admin.register(WatchEntry)
class WatchEntryAdmin(ModelAdmin):
	"""Watch-order entries. Ordering is handled by the form's "insert after" chooser."""

	form = WatchEntryAdminForm
	list_display = ("title", "track", "position", "release_year", "media_type", "poster_status", "is_published")
	list_filter = ("track", "collections", "media_type", "is_published")
	search_fields = ("title", "slug")
	prepopulated_fields = {"slug": ("title",)}
	filter_horizontal = ("prerequisites", "collections")
	autocomplete_fields = ("movie",)
	readonly_fields = ("poster_preview",)
	ordering = ("track__lane_order", "position", "pk")
	actions = [renormalize_positions, fetch_tmdb_metadata, refetch_tmdb_metadata]

	class Media:
		js = ("connections/watch_entry_movie_search.js",)

	fieldsets = (
		(None, {"fields": ("title", "slug", "track", "collections", "media_type", "is_published")}),
		("Placement", {
			"fields": ("insert_after", "position", "connects_to_previous", "prerequisites"),
			"description": "Order inside a column comes from 'Insert after'. Untick 'Connects to "
			               "previous' to drop the incoming arrow while keeping the slot. "
			               "Prerequisites are only for merges across columns, like the X-Men lane "
			               "feeding into Doomsday.",
		}),
		("Poster", {
			"fields": ("poster_preview", "poster_path"),
			"description": "Leave the path blank and a matching file in static/public/watch-order/ "
			               "is found automatically on save. Edit it directly to override.",
		}),
		("Details", {
			"fields": ("release_year", "runtime_minutes", "episode_count", "note", "movie"),
			"description": "Left blank on a new entry, these are looked up on TMDB when you save. "
			               "Runtime on a series is per episode.",
		}),
		("TMDB", {
			"fields": ("tmdb_id", "tmdb_type", "tmdb_season"),
			"classes": ("collapse",),
			"description": "Filled in by the first lookup. Matched the wrong title? Find the right one on "
			               "themoviedb.org - the id is in the URL, e.g. /movie/<b>1726</b>-iron-man - put it "
			               "in Tmdb id, set Tmdb type to match (movie or tv), save, then pick this entry in "
			               "the list and run <b>Re-fetch from TMDB (replace existing values)</b>. The plain "
			               "'Fetch missing metadata' action only fills blanks and will not correct it.",
		}),
	)

	def get_queryset(self, request):
		return super().get_queryset(request).select_related("track")

	def save_model(self, request, obj, form, change):
		"""On create, fill any blank metadata from TMDB.

		Deliberately after the save and wrapped: a slow or missing TMDB must
		never stop an entry being added, so a failure is reported and moved past.
		"""
		super().save_model(request, obj, form, change)
		if change:
			return

		# Only say anything when a lookup would actually have helped, so an entry
		# filled in by hand does not nag.
		wanted = [
			field for field in ("release_year", "runtime_minutes")
			if getattr(obj, field) in (None, "")
		]

		if not tmdb.is_configured():
			if wanted:
				messages.info(
					request,
					"Saved. Automatic lookups are off, so year and runtime were left blank - "
					"add TMDB_API_KEY to your .env to have them filled in.",
				)
			return

		try:
			filled = tmdb.apply_to_entry(obj)
		except tmdb.TMDBError as error:
			messages.warning(request, f"Saved, but the TMDB lookup failed: {error}")
			return

		if filled:
			WatchOrderService.invalidate_cache()
			messages.info(request, "Filled from TMDB: " + ", ".join(filled) + ".")
		elif wanted:
			messages.warning(request, "Saved, but TMDB had nothing to fill in for this title.")

	@admin.display(description="Current poster")
	def poster_preview(self, entry):
		"""Show the resolved image and its path, so a wrong auto-match is obvious."""
		if not entry.pk:
			return "Saving will look for a matching poster file and fill the path in below."
		if not entry.poster_path:
			return "No poster yet - this entry renders as a text card."

		if not finders.find(entry.poster_path):
			return format_html(
				'<span style="color:#ef4444">File not found:</span> <code>{}</code>', entry.poster_path
			)
		return format_html(
			'<div style="display:flex;gap:1rem;align-items:center">'
			'<img src="{}" style="height:9rem;border-radius:.4rem;border:1px solid rgba(255,255,255,.15)">'
			'<code style="font-size:.8rem">{}</code></div>',
			static(entry.poster_path),
			entry.poster_path,
		)

	@admin.display(description="Poster")
	def poster_status(self, entry):
		"""Flag entries whose poster file has not been committed yet.

		Entries added from production render as text cards until their image
		lands in static/public/watch-order/, so this is the column that says
		which ones still need one.
		"""
		if not entry.poster_path:
			return mark_safe('<span style="color:#f59e0b">— none</span>')
		if finders.find(entry.poster_path):
			return mark_safe('<span style="color:#22c55e">✓ found</span>')
		return format_html('<span style="color:#ef4444" title="{}">✗ missing file</span>', entry.poster_path)


@admin.register(WatchCollection)
class WatchCollectionAdmin(ModelAdmin):
	"""Curated cross-track lists, e.g. "Doomsday Prep"."""

	list_display = ("name", "slug", "entry_count", "display_order", "is_active")
	list_editable = ("display_order", "is_active")
	prepopulated_fields = {"slug": ("name",)}
	search_fields = ("name",)

	def get_queryset(self, request):
		return super().get_queryset(request).annotate(_entry_count=Count("entries"))

	@admin.display(description="Entries", ordering="_entry_count")
	def entry_count(self, collection):
		return collection._entry_count


@admin.register(WatchOrderConfig)
class WatchOrderConfigAdmin(ModelAdmin):
	"""Display settings for the chart."""

	list_display = ("__str__", "items_per_row")

	def has_add_permission(self, request):
		# Only allow a single config instance.
		return not WatchOrderConfig.objects.exists()


@admin.register(WatchProgress)
class WatchProgressAdmin(ModelAdmin):
	"""Read-only view of who has watched what."""

	list_display = ("user", "entry", "watched_at")
	list_filter = ("entry__track", "watched_at")
	search_fields = ("user__email", "entry__title")
	autocomplete_fields = ("entry",)

	def has_add_permission(self, request):
		return False

	def has_change_permission(self, request, obj=None):
		return False
