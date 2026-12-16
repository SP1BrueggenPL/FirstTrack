import json
import base64
import datetime
import logging
import re
from .pdf_views import pdf_etap1, pdf_etap2, pdf_etap3
from django.core.cache import cache
from django.core.paginator import Paginator
from django.core.files.storage import default_storage
from django.db.models import Q
from django.shortcuts import render, get_object_or_404, redirect
from django.urls import reverse
from django.contrib import messages
from django.contrib.auth import authenticate, login as auth_login
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import slugify
from django.core.mail import send_mail, EmailMessage
from django.conf import settings
from django.views.decorators.http import require_POST
from django.contrib.auth.decorators import login_required

from .models import (
    FirstProduction, ChecklistBefore, ChecklistAfter, PostReleaseChecklist, ProductionPhoto,
    EmailLog, EmailSettings, UserProfile, NotificationRecipient, DEPT_CHOICES, ITEM_STATUS,
    PackagingItem, PackagingCorrection, SensoryParam, SensoryCorrection,
)
from .forms import (
    FirstProductionForm, SAPImportForm, SAPExcelImportForm,
    ChecklistBeforeForm,
    ChecklistAfterSensoryForm, ChecklistAfterPackagingForm, ChecklistAfterAcceptanceForm,
    ChecklistAfterHeaderForm, LinkPackagingForm, PostReleaseChecklistForm,
    SensoryParamFormSet, PackagingItemFormSet,
    UserCreateForm, UserEditForm, UserChipForm, UserImportRowForm, UserBulkImportForm,
    NotificationRecipientForm,
    SENSORY_TEAM_FIELD_DEPTS, PACKAGING_TEAM_FIELD_DEPTS, PACKAGING_TEAM_NA_FIELDS,
)

logger = logging.getLogger(__name__)

LOGIN_MAX_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 300

# Klucze sesji śledzące drugi krok logowania (hasło) - login (nazwa
# użytkownika) jest już zweryfikowany, ale użytkownik jeszcze nie jest
# zalogowany (auth_login wywoływane dopiero po podaniu/ustawieniu
# poprawnego hasła).
_PENDING_LOGIN_USER_KEY = 'pending_login_user_id'
_PENDING_LOGIN_NEXT_KEY = 'pending_login_next'


def _client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', 'unknown')


def _safe_next(request, next_url):
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return next_url
    return ''


def login_view(request):
    """Logowanie login (nazwa użytkownika) + hasło.

    Konto bez ustawionego jeszcze hasła (nowo utworzone, albo zresetowane
    przez admina z panelu użytkowników) prosi o ustawienie nowego hasła
    zamiast go weryfikować - użytkownik ustawia je sam, tak jak przy
    pierwszym logowaniu."""
    if request.user.is_authenticated:
        return redirect('dashboard')

    if request.GET.get('cancel'):
        request.session.pop(_PENDING_LOGIN_USER_KEY, None)
        request.session.pop(_PENDING_LOGIN_NEXT_KEY, None)
        return redirect('login')

    cache_key = f'login_fail_{_client_ip(request)}'
    locked_out = cache.get(cache_key, 0) >= LOGIN_MAX_ATTEMPTS
    error = None
    password_errors = []
    next_url = (request.POST.get('next') or request.GET.get('next')
                or request.session.get(_PENDING_LOGIN_NEXT_KEY) or '')

    pending_user = None
    pending_user_id = request.session.get(_PENDING_LOGIN_USER_KEY)
    if pending_user_id:
        pending_user = User.objects.filter(pk=pending_user_id, is_active=True).first()
        if pending_user is None:
            request.session.pop(_PENDING_LOGIN_USER_KEY, None)

    stage = 'username'
    if pending_user is not None:
        stage = 'set_password' if not pending_user.has_usable_password() else 'verify_password'

    if request.method == 'POST' and not locked_out:
        if stage == 'username':
            username = request.POST.get('username', '').strip()
            user = User.objects.filter(username__iexact=username, is_active=True).first()
            if user is not None:
                request.session[_PENDING_LOGIN_USER_KEY] = user.pk
                if next_url:
                    request.session[_PENDING_LOGIN_NEXT_KEY] = next_url
                return redirect('login')
            cache.set(cache_key, cache.get(cache_key, 0) + 1, LOGIN_LOCKOUT_SECONDS)
            error = True

        elif stage == 'set_password':
            password = request.POST.get('new_password', '')
            password_confirm = request.POST.get('new_password_confirm', '')
            if password != password_confirm:
                password_errors = ['Hasła nie są identyczne.']
            else:
                try:
                    validate_password(password, user=pending_user)
                except ValidationError as e:
                    password_errors = e.messages
            if password_errors:
                error = 'password_invalid'
            else:
                pending_user.set_password(password)
                pending_user.save(update_fields=['password'])
                cache.delete(cache_key)
                request.session.pop(_PENDING_LOGIN_USER_KEY, None)
                request.session.pop(_PENDING_LOGIN_NEXT_KEY, None)
                # Backend jawnie - `pending_user` jest tu świeżo pobrany z bazy
                # (nie obiektem zwróconym przez authenticate() w poprzednim
                # requeście), więc nie ma na sobie atrybutu `.backend`, którego
                # login() normalnie by szukał.
                auth_login(request, pending_user, backend='django.contrib.auth.backends.ModelBackend')
                return redirect(_safe_next(request, next_url) or 'dashboard')

        elif stage == 'verify_password':
            password = request.POST.get('password', '')
            user = authenticate(request, username=pending_user.username, password=password)
            if user is not None:
                cache.delete(cache_key)
                request.session.pop(_PENDING_LOGIN_USER_KEY, None)
                request.session.pop(_PENDING_LOGIN_NEXT_KEY, None)
                auth_login(request, user)
                return redirect(_safe_next(request, next_url) or 'dashboard')
            cache.set(cache_key, cache.get(cache_key, 0) + 1, LOGIN_LOCKOUT_SECONDS)
            error = True

        locked_out = cache.get(cache_key, 0) >= LOGIN_MAX_ATTEMPTS

    return render(request, 'productions/login.html', {
        'error': error, 'locked_out': locked_out, 'next': next_url,
        'stage': stage, 'password_errors': password_errors,
    })


# ──────────────────────────────────────────────
# Dashboard
# ──────────────────────────────────────────────

@login_required
def dashboard(request):
    _send_due_production_reminders()
    _send_24h_before_production_reminders()

    productions = FirstProduction.objects.select_related(
        'person_sd', 'acceptor'
    ).all()

    status_filter = request.GET.get('status', '')
    search = request.GET.get('q', '')

    if status_filter:
        productions = productions.filter(status=status_filter)
    if search:
        from django.db.models import Q
        productions = productions.filter(
            Q(product_name__icontains=search) |
            Q(sap_zlecenie__icontains=search) |
            Q(sap_material__icontains=search) |
            Q(layout__icontains=search) |
            Q(zmiany__icontains=search) |
            Q(typ_produkcji__icontains=search) |
            Q(person_sd__first_name__icontains=search) |
            Q(person_sd__last_name__icontains=search)
        )

    context = {
        'productions': productions,
        'status_choices': FirstProduction.STATUS_CHOICES,
        'status_filter': status_filter,
        'search': search,
        'counts': {
            'total':     FirstProduction.objects.count(),
            'nowa':      FirstProduction.objects.filter(status='nowa').count(),
            'etap1':     FirstProduction.objects.filter(status='etap1').count(),
            'etap2':     FirstProduction.objects.filter(status='etap2').count(),
            'etap3':     FirstProduction.objects.filter(status='etap3').count(),
            'zwolniona': FirstProduction.objects.filter(status='zwolniona').count(),
        },
    }
    return render(request, 'productions/dashboard.html', context)


# ──────────────────────────────────────────────
# Import SAP (AI ekstrakcja)
# ──────────────────────────────────────────────

def _default_scope_for_material(sap_material):
    """Zlecenia z 5-cyfrowym numerem materiału są zwykle samym pakowaniem
    (FERT); pozostałe domyślnie zakładamy jako pełny proces (sensoryka +
    pakowanie) - użytkownik może to zmienić per wiersz przed dodaniem."""
    material = (sap_material or '').strip()
    return 'packaging' if material.isdigit() and len(material) == 5 else 'full'


@login_required
def import_sap(request):
    form = SAPImportForm()
    excel_form = SAPExcelImportForm()
    extracted = None

    if request.method == 'POST':
        if 'excel_file' in request.FILES:
            excel_form = SAPExcelImportForm(request.POST, request.FILES)
            if excel_form.is_valid():
                try:
                    extracted = _extract_sap_data_from_excel(request.FILES['excel_file'])
                except ExcelImportError as e:
                    messages.error(request, str(e))
                    extracted = None
                else:
                    if extracted:
                        request.session['sap_extracted'] = extracted
                        messages.success(request, f'Wczytano z Excela: {len(extracted)} wierszy. Sprawdź i zatwierdź poniżej.')
                    else:
                        messages.error(request, 'Plik nie zawierał żadnych wierszy z danymi.')
        else:
            form = SAPImportForm(request.POST, request.FILES)
            if form.is_valid():
                image_file = request.FILES['screenshot']
                image_data = image_file.read()
                image_b64  = base64.standard_b64encode(image_data).decode('utf-8')
                media_type = image_file.content_type or 'image/jpeg'

                extracted = _extract_sap_data(image_b64, media_type)
                if extracted:
                    request.session['sap_extracted'] = extracted
                    messages.success(request, f'AI wyciągnął dane: {len(extracted)} wierszy. Sprawdź i zatwierdź poniżej.')
                else:
                    messages.error(request, 'Nie udało się wyciągnąć danych. Sprawdź klucz API lub spróbuj ręcznie.')

    prefill = request.session.pop('sap_extracted', None)
    if prefill:
        for row in prefill:
            row['scope'] = _default_scope_for_material(row.get('sap_material'))

    return render(request, 'productions/import_sap.html', {
        'form': form,
        'excel_form': excel_form,
        'extracted': prefill,
        'scope_choices': FirstProduction.SCOPE_CHOICES,
    })


def _extract_sap_data(image_b64: str, media_type: str) -> list | None:
    endpoint = getattr(settings, 'AZURE_OPENAI_ENDPOINT', '')
    api_key  = getattr(settings, 'AZURE_OPENAI_KEY', '')
    deployment = getattr(settings, 'AZURE_OPENAI_DEPLOYMENT', 'gpt-4o')

    if not api_key or not endpoint:
        logger.warning('AZURE_OPENAI_KEY / AZURE_OPENAI_ENDPOINT nie ustawione')
        return None

    try:
        from openai import AzureOpenAI
        client = AzureOpenAI(
            api_key=api_key,
            azure_endpoint=endpoint,
            api_version='2024-08-01-preview',
        )

        prompt = """Masz przed sobą screenshot tabeli z SAP lub tabeli planowania produkcji.
Typowy układ kolumn (nie wszystkie muszą wystąpić, kieruj się nagłówkami widocznymi
na zrzucie): Zlecenie, Zakład, Kontrola, Materiał, Krótki tekst materiału, Il. post.,
Il. potw., Il. dostar. (szt./KG), Jed., RozpWgHarm, Zak./harm., TK/TW.

Wyciągnij WSZYSTKIE wiersze danych i zwróć je jako JSON array. Pomiń wiersz nagłówka
oraz ewentualny wiersz podsumowania/sum na dole tabeli (np. wyróżniony innym kolorem,
z samymi sumami ilości) - to NIE jest wiersz zlecenia.

SPOSÓB PRACY - to najważniejsza część tego zadania, bo w praktyce najczęstszym błędem
jest "zgubienie" wyrównania wierszy w gęstej tabeli i przypisanie wartości z jednego
wiersza do innego:
1. Przejdź przez tabelę dokładnie jeden wiersz na raz, od góry do dołu.
2. Dla KAŻDEGO wiersza osobno zlokalizuj go najpierw po całej linii poziomej (wszystkie
   komórki tego samego wiersza mają tę samą wysokość/linię bazową), a dopiero potem
   odczytaj z niej numer zlecenia, materiału, opis i datę - nigdy nie odczytuj jednej
   kolumny dla wszystkich wierszy naraz, bo to właśnie prowadzi do pomyłek wyrównania.
   Kolumny "Zakład" (zwykle stała wartość, np. "4000") i "Kontrola" są dobrym wizualnym
   punktem odniesienia pozwalającym potwierdzić, że wciąż czytasz właściwy wiersz.
3. Zanim przejdziesz do kolejnego wiersza, zapamiętaj wartości właśnie odczytane - numer
   zlecenia i numer materiału w DOWOLNYCH dwóch różnych wierszach tej tabeli praktycznie
   nigdy nie są identyczne. Jeśli wartość, którą właśnie odczytałeś, jest identyczna z
   wartością z poprzedniego wiersza, to prawie na pewno pomyłka wyrównania - wróć i
   odczytaj ten wiersz jeszcze raz, dokładniej.
4. Na koniec policz wiersze danych widoczne na zrzucie i upewnij się, że zwracasz
   dokładnie tyle samo obiektów w JSON - ani więcej, ani mniej.

Każdy wiersz to obiekt z dokładnie tymi polami:
- sap_zlecenie    - numer z kolumny "Zlecenie", zwykle 8-cyfrowa liczba (np. "11366717").
                    Przepisz cyfra po cyfrze, nie zgaduj.
- sap_material    - numer z kolumny "Materiał" (np. "124886" albo "28206").
                    Przepisz cyfra po cyfrze, nie zgaduj.
- product_name    - pełny tekst z kolumny "Krótki tekst materiału" (opis produktu),
                    razem z ewentualnymi oznaczeniami na końcu (np. "QSL", "ZS", "KIB").
- data_produkcji  - data z kolumny "RozpWgHarm" (rozpoczęcie wg harmonogramu - to jest
                    planowana data produkcji). NIE bierz daty z kolumny "Zak./harm."
                    (zakończenie wg harmonogramu) - to inna data, przesunięta zwykle o
                    kilka dni do przodu; przy każdym wierszu świadomie sprawdź, że bierzesz
                    kolumnę leżącą bliżej lewej strony (RozpWgHarm), nie tę po prawej.
                    Format w tabeli to zwykle DD.MM.RRRR lub D.MM.RRRR - zamień na RRRR-MM-DD.

Jeśli jakiejś cyfry lub znaku nie jesteś pewien (nieczytelne, zasłonięte, ucięte), zwróć
pusty string "" dla tego pola zamiast zgadywać - błędna cyfra w numerze zlecenia/materiału
jest gorsza niż brak danych, bo trafi do systemu produkcyjnego.
Zwróć TYLKO JSON array, bez żadnego dodatkowego tekstu, komentarzy ani formatowania markdown."""

        response = client.chat.completions.create(
            model=deployment,
            max_tokens=4000,
            messages=[{
                'role': 'user',
                'content': [
                    {
                        'type': 'image_url',
                        'image_url': {'url': f'data:{media_type};base64,{image_b64}'},
                    },
                    {'type': 'text', 'text': prompt},
                ],
            }],
        )

        text = response.choices[0].message.content.strip()
        # Usuń ewentualne bloki markdown
        if '```' in text:
            parts = text.split('```')
            for part in parts:
                part = part.strip()
                if part.startswith('json'):
                    part = part[4:].strip()
                if part.startswith('['):
                    text = part
                    break
        return json.loads(text)

    except Exception as e:
        logger.error('Błąd ekstrakcji SAP (Azure OpenAI): %s', e, exc_info=True)
        return None


def _normalize_sap_excel_cell(value):
    """Excel często przechowuje numery zlecenia/materiału jako liczby (np.
    11366717.0) - trzeba je zamienić na zwykły string bez '.0' na końcu."""
    if value is None:
        return ''
    if isinstance(value, float):
        return str(int(value)) if value == int(value) else str(value)
    if isinstance(value, int):
        return str(value)
    return str(value).strip()


def _normalize_sap_excel_date(value):
    """Komórka z datą w Excelu wraca jako datetime.date/datetime (gdy kolumna
    ma format daty) albo jako zwykły tekst DD.MM.RRRR - oba przypadki trzeba
    sprowadzić do RRRR-MM-DD, tak samo jak w ekstrakcji AI ze screenshotu."""
    if value is None or value == '':
        return ''
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.strftime('%Y-%m-%d')
    text = str(value).strip()
    m = re.match(r'^(\d{1,2})\.(\d{1,2})\.(\d{4})$', text)
    if m:
        day, month, year = m.groups()
        return f'{year}-{int(month):02d}-{int(day):02d}'
    return text


# Nagłówki akceptowane w pliku Excel (bez rozróżniania wielkości liter) -
# zgodnie z opisem w import_sap.html ("zlecenie, materiał, opis/krótki tekst,
# data produkcji"), z kilkoma typowymi wariantami nazw kolumn.
_SAP_EXCEL_COLUMN_MAP = {
    'zlecenie': 'sap_zlecenie', 'nr zlecenia': 'sap_zlecenie', 'zlecenie sap': 'sap_zlecenie',
    'materiał': 'sap_material', 'material': 'sap_material', 'nr materiału': 'sap_material',
    'opis': 'product_name', 'krótki tekst': 'product_name',
    'krótki tekst materiału': 'product_name', 'opis/krótki tekst': 'product_name',
    'data produkcji': 'data_produkcji', 'data prod.': 'data_produkcji', 'data prod': 'data_produkcji',
    # Format eksportu z SAP (plik od Marcina) nie ma kolumny "Data produkcji"
    # wprost - najbliższa znaczeniowo jest planowany start wg harmonogramu.
    'godz. rozp. wg harm.': 'data_produkcji',
}


def _extract_sap_data_from_excel(excel_file) -> list:
    """Parsuje plik .xlsx z kolumnami Zlecenie/Materiał/Opis/Data produkcji -
    alternatywa dla ekstrakcji AI ze screenshotu, dla danych już dostępnych w
    Excelu (np. eksport z SAP). Zwraca wiersze w tym samym kształcie co
    _extract_sap_data, żeby mogły współdzielić podgląd/zatwierdzanie
    (patrz import_sap/api_prefill_sap)."""
    try:
        import openpyxl
    except ImportError as e:
        logger.error('openpyxl nie jest zainstalowany - nie można zaimportować z Excela: %s', e)
        raise ExcelImportError(
            'Nie udało się przetworzyć pliku: biblioteka openpyxl nie jest zainstalowana na serwerze. '
            'Skontaktuj się z administratorem systemu.'
        ) from e

    try:
        wb = openpyxl.load_workbook(excel_file, data_only=True)
    except Exception as e:
        logger.error('Błąd wczytywania pliku Excel (import SAP): %s', e, exc_info=True)
        raise ExcelImportError('Nie udało się wczytać pliku - sprawdź, czy to poprawny plik .xlsx.') from e

    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []

    header = [str(c or '').strip().lower() for c in rows[0]]
    idx = {}
    for i, name in enumerate(header):
        field = _SAP_EXCEL_COLUMN_MAP.get(name)
        if field and field not in idx:
            idx[field] = i
    required = ('sap_zlecenie', 'sap_material', 'product_name', 'data_produkcji')
    if any(f not in idx for f in required):
        # Nagłówek nierozpoznany - zakładamy kolejność kolumn A/B/C/D.
        idx = {'sap_zlecenie': 0, 'sap_material': 1, 'product_name': 2, 'data_produkcji': 3}

    def cell(row, field):
        i = idx.get(field)
        return row[i] if i is not None and i < len(row) else None

    extracted = []
    for row in rows[1:]:
        if not any(row):
            continue
        sap_zlecenie = _normalize_sap_excel_cell(cell(row, 'sap_zlecenie'))
        # Eksporty z SAP (np. plik od Marcina) kończą się wierszami
        # podsumowania (same sumy ilości, bez numeru zlecenia) - pomijamy je,
        # inaczej trafiłyby do podglądu jako puste "produkcje".
        if not sap_zlecenie:
            continue
        extracted.append({
            'sap_zlecenie': sap_zlecenie,
            'sap_material': _normalize_sap_excel_cell(cell(row, 'sap_material')),
            'product_name': str(cell(row, 'product_name') or '').strip(),
            'data_produkcji': _normalize_sap_excel_date(cell(row, 'data_produkcji')),
        })
    return extracted


# ──────────────────────────────────────────────
# API – prefill z SAP
# ──────────────────────────────────────────────

@login_required
@require_POST
def api_prefill_sap(request):
    try:
        rows = json.loads(request.body)
        created_productions = []
        skipped_zlecenia = []
        for data in rows:
            sap_zlecenie = (data.get('sap_zlecenie') or '').strip()
            # AI mogła odczytać zlecenie, które już jest w systemie - pomijamy je,
            # żeby nie dodawać tej samej produkcji drugi raz.
            if sap_zlecenie and FirstProduction.objects.filter(sap_zlecenie=sap_zlecenie).exists():
                skipped_zlecenia.append(sap_zlecenie)
                continue
            date_val = data.get('data_produkcji') or None
            scope = data.get('scope') or 'full'
            if scope not in dict(FirstProduction.SCOPE_CHOICES):
                scope = 'full'
            prod = FirstProduction.objects.create(
                sap_zlecenie=sap_zlecenie,
                sap_material=data.get('sap_material', ''),
                product_name=data.get('product_name', '') or 'Nowa produkcja',
                data_produkcji=date_val,
                scope=scope,
            )
            created_productions.append(prod)
        _notify_new_productions(created_productions)
        return JsonResponse({
            'ok': True,
            'created': len(created_productions),
            'skipped_existing': skipped_zlecenia,
        })
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=400)


# ──────────────────────────────────────────────
# Nowa / edycja produkcji
# ──────────────────────────────────────────────

@login_required
def production_new(request):
    prefill = request.session.pop('sap_prefill', None)
    initial = {}
    if prefill:
        # Mapuj pola z AI do pól formularza
        initial = {
            'sap_zlecenie':  prefill.get('sap_zlecenie', ''),
            'sap_material':  prefill.get('sap_material', ''),
            'product_name':  prefill.get('product_name', ''),
            'data_produkcji': prefill.get('data_produkcji', '') or None,
        }

    form = FirstProductionForm(initial=initial, user=request.user)
    if request.method == 'POST':
        form = FirstProductionForm(request.POST, request.FILES, user=request.user)
        if form.is_valid():
            prod = form.save()
            # Auto-fill email akceptującego jeśli nie wpisano
            if prod.acceptor and not prod.acceptor_email:
                prod.acceptor_email = prod.acceptor.email
                prod.save(update_fields=['acceptor_email'])
            _notify_new_productions([prod])
            messages.success(request, f'Produkcja „{prod.product_name}" została dodana.')
            return redirect('production_detail', pk=prod.pk)

    return render(request, 'productions/production_form.html', {
        'form': form, 'title': 'Nowa pierwsza produkcja',
    })


@login_required
def production_edit(request, pk):
    prod = get_object_or_404(FirstProduction, pk=pk)
    if prod.status == 'zwolniona':
        messages.error(request, 'Produkcja zwolniona do sprzedaży – edycja jest zablokowana.')
        return redirect('production_detail', pk=pk)
    form = FirstProductionForm(instance=prod, user=request.user)
    if request.method == 'POST':
        form = FirstProductionForm(request.POST, request.FILES, instance=prod, user=request.user)
        if form.is_valid():
            date_changed = 'data_produkcji' in form.changed_data
            old_date = prod.data_produkcji
            prod = form.save()
            if date_changed:
                _notify_production_date_changed(prod, request.user, old_date)
            if prod.acceptor and not prod.acceptor_email:
                prod.acceptor_email = prod.acceptor.email
                prod.save(update_fields=['acceptor_email'])
            messages.success(request, 'Dane produkcji zaktualizowane.')
            return redirect('production_detail', pk=prod.pk)

    link_form = None
    if prod.is_sensory_only:
        link_form = LinkPackagingForm(production=prod)
        # Formularz łączenia jest zadeklarowany w szablonie poza głównym
        # <form> tej strony (zagnieżdżone <form> są nieprawidłowym HTML-em i
        # psują submit obu formularzy) - to pole musi więc wskazywać na
        # niego przez atrybut form=, żeby jego wartość została wysłana.
        link_form.fields['packaging_production'].widget.attrs['form'] = 'link-packaging-form'

    return render(request, 'productions/production_form.html', {
        'form': form, 'production': prod,
        'title': f'Edytuj: {prod.product_name}',
        'link_form': link_form,
    })


def _can_confirm_production_date(user):
    """Potwierdzenie daty produkcji (na wypadek jej zmiany) jest dostępne
    tylko dla działu Planowania (SC) - dopóki go nie klikną, datę może
    zmieniać dział SD (patrz PRODUCTION_FIELD_DEPT_LOCKS w forms.py); po
    potwierdzeniu pole jest zablokowane dla wszystkich poza adminem."""
    if user.is_staff:
        return True
    dept = getattr(getattr(user, 'profile', None), 'department', '') or ''
    return dept == 'SC'


@login_required
@require_POST
def confirm_production_date(request, pk):
    prod = get_object_or_404(FirstProduction, pk=pk)
    if not _can_confirm_production_date(request.user):
        messages.error(request, 'Potwierdzenie daty produkcji jest dostępne tylko dla działu Planowania (SC).')
        return redirect('production_detail', pk=pk)
    if prod.data_confirmed_at:
        messages.info(request, 'Data produkcji została już potwierdzona wcześniej.')
        return redirect('production_detail', pk=pk)

    prod.data_confirmed_at = timezone.now()
    prod.save(update_fields=['data_confirmed_at'])

    subject = f'[FirstTrack] Potwierdzono datę produkcji: {prod.product_name}'
    body = '\n'.join([
        f'Dział Planowania (SC) potwierdził datę produkcji dla: {prod.product_name}',
        f'Zlecenie SAP:   {prod.sap_zlecenie or "–"}',
        f'Data produkcji: {prod.data_produkcji or "–"}',
        f'Potwierdził:    {request.user.get_full_name() or request.user.username}',
        '',
        f'Otwórz aplikację: {settings.FIRSTTRACK_APP_URL}',
        '',
        '-- FirstTrack, H. & J. Brüggen KG --',
    ])
    _send_and_log(prod, subject, body, sorted(_notification_pool_emails()))

    messages.success(request, 'Data produkcji została potwierdzona i zablokowana do edycji.')
    return redirect('production_detail', pk=pk)


def _notify_production_date_changed(prod, user, old_date):
    """Data produkcji jest na tyle istotna (harmonogram, zespół, dział
    Planowania), że każda jej zmiana zapisana w formularzu produkcji wysyła
    powiadomienie do puli - również wtedy, gdy zmienia ją SC mimo wcześniej
    potwierdzonej daty (patrz FirstProductionForm.__init__)."""
    dept = getattr(getattr(user, 'profile', None), 'department', '') or '–'
    subject = f'[FirstTrack] Zmieniono datę produkcji: {prod.product_name}'
    body = '\n'.join([
        f'Dział {dept} zmienił datę produkcji dla: {prod.product_name}',
        f'Zlecenie SAP:    {prod.sap_zlecenie or "–"}',
        f'Poprzednia data: {old_date or "–"}',
        f'Nowa data:       {prod.data_produkcji or "–"}',
        f'Zmienił:         {user.get_full_name() or user.username}',
        '',
        f'Otwórz aplikację: {settings.FIRSTTRACK_APP_URL}',
        '',
        '-- FirstTrack, H. & J. Brüggen KG --',
    ])
    _send_and_log(prod, subject, body, sorted(_notification_pool_emails()))


# ──────────────────────────────────────────────
# Szczegóły produkcji
# ──────────────────────────────────────────────

@login_required
def production_detail(request, pk):
    prod = get_object_or_404(
        FirstProduction.objects.select_related(
            'person_rd', 'person_sc', 'person_ql', 'person_qa',
            'person_sd', 'person_pp', 'person_ce', 'person_te',
            'acceptor', 'linked_production',
        ),
        pk=pk
    )

    if prod.status == 'zwolniona':
        edit_form = None
    elif request.method == 'POST' and 'save_basic' in request.POST:
        edit_form = FirstProductionForm(request.POST, instance=prod, user=request.user)
        if edit_form.is_valid():
            date_changed = 'data_produkcji' in edit_form.changed_data
            old_date = prod.data_produkcji
            saved_prod = edit_form.save()
            if date_changed:
                _notify_production_date_changed(saved_prod, request.user, old_date)
            messages.success(request, 'Dane produkcji zaktualizowane.')
            return redirect('production_detail', pk=pk)
    else:
        edit_form = FirstProductionForm(instance=prod, user=request.user)

    checklist_before = getattr(prod, 'checklist_before', None)
    checklist_after  = getattr(prod, 'checklist_after',  None)

    if checklist_after:
        cb = checklist_before
        update_fields = []
        if checklist_after.production_date is None and prod.data_produkcji:
            checklist_after.production_date = prod.data_produkcji
            update_fields.append('production_date')
        if not checklist_after.packaging_line and prod.packaging_line:
            checklist_after.packaging_line = prod.packaging_line
            update_fields.append('packaging_line')
        if cb:
            if not checklist_after.yield_kg and cb.planned_yield_kg:
                checklist_after.yield_kg = cb.planned_yield_kg
                update_fields.append('yield_kg')
            if not checklist_after.yield_takty and cb.planned_yield_takty:
                checklist_after.yield_takty = cb.planned_yield_takty
                update_fields.append('yield_takty')
        if update_fields:
            checklist_after.save(update_fields=update_fields)

    confirmations = []
    if checklist_before:
        confirmations = [
            ('R&D', checklist_before.confirm_rd),
            ('SD',  checklist_before.confirm_sd),
            ('SC',  checklist_before.confirm_sc),
            ('QA',  checklist_before.confirm_qa),
            ('QL',  checklist_before.confirm_ql),
            ('PT',  checklist_before.confirm_te),
            ('PP',  checklist_before.confirm_pp),
        ]

    # Zdjęcia z akceptacji/pakowania - podgląd w samej aplikacji, nie tylko w
    # mailu i PDF-ie. Dla powiązanej pary sensoryka/pakowanie zbieramy je z
    # obu stron (patrz pdf_views._linked_checklist_data - ten sam pomysł).
    # Pakowanie ma zawsze dokładnie jedną powiązaną sensorykę (linked_production),
    # sensoryka może mieć ich wiele (linked_packaging_set) - stąd oba źródła.
    gallery_checklists = [checklist_after]
    if prod.linked_production:
        gallery_checklists.append(getattr(prod.linked_production, 'checklist_after', None))
    gallery_checklists += [getattr(p, 'checklist_after', None) for p in prod.linked_packaging_set.all()]
    gallery_photos = [
        getattr(ca, field) for ca in gallery_checklists if ca
        for field in ('photo_1', 'photo_2', 'photo_3', 'photo_4') if getattr(ca, field)
    ]

    # Produkcje powiązane, których checklista Etapu III jeszcze nie jest
    # ukończona - pakowanie ma zawsze jedną powiązaną sensorykę, sensoryka
    # może mieć ich wiele (patrz linked_packaging_set), stąd oba źródła.
    pending_linked = []
    if prod.linked_production:
        linked_ca = getattr(prod.linked_production, 'checklist_after', None)
        if not linked_ca or not linked_ca.completed_at:
            pending_linked.append(prod.linked_production)
    for pkg in prod.linked_packaging_set.all():
        pkg_ca = getattr(pkg, 'checklist_after', None)
        if not pkg_ca or not pkg_ca.completed_at:
            pending_linked.append(pkg)

    return render(request, 'productions/production_detail.html', {
        'production': prod,
        'edit_form': edit_form,
        'checklist_before': checklist_before,
        'checklist_before_progress': _checklist_before_progress(checklist_before, prod) if checklist_before else None,
        'checklist_after':  checklist_after,
        'checklist_confirmations': confirmations,
        'pending_linked_productions': pending_linked,
        'etap2_ready': _etap2_fully_done(prod),
        'can_release': _can_release(request.user),
        'can_confirm_production_date': _can_confirm_production_date(request.user),
        'can_fill_post_release': _can_fill_post_release(request.user),
        'post_release_checklist': getattr(prod, 'post_release_checklist', None),
        'gallery_photos': gallery_photos,
    })


# ──────────────────────────────────────────────
# Etap I – Checklista przed
# ──────────────────────────────────────────────

# Każdy wiersz checklisty ma jeden lub więcej działów nadzorujących (patrz
# kolumna "Nadzór" w checklist_before.html) - poza swoim działem użytkownik
# widzi wiersz, ale nie może go edytować. Wiersze testu pakowania (nadzór
# wpisywany ręcznie per pozycja, nie stały dział) i "Linia pakująca" w
# nagłówku nie mają tu odpowiednika - zostają edytowalne dla każdego.
CHECKLIST_BEFORE_ROW_FIELDS = [
    (['order_updated_status', 'order_updated_uwagi'], ['SC']),
    (['pwpr_status', 'pwpr_uwagi'], ['SC']),
    (['pwpr_manual_status', 'pwpr_manual_uwagi'], ['SC']),
    (['analysis_form_status', 'analysis_form_version'], ['QA']),
    (['zero_sample_status', 'zero_sample_uwagi'], ['RD', 'QL']),
    (['production_card_status', 'production_card_uwagi'], ['RD', 'QA']),
    (['machine_suitable_production_status', 'machine_suitable_production_uwagi'], ['TE', 'RD']),
    (['machine_suitable_packaging_status', 'machine_suitable_packaging_uwagi'], ['CE', 'PP']),
    (['packaging_layout_status', 'packaging_layout_uwagi'], ['SD']),
    (['collective_label_status', 'collective_label_uwagi'], ['SD']),
    (['date_format_status', 'date_format_uwagi'], ['SD']),
    (['bom_set_status', 'bom_set_uwagi'], ['QA']),
    (['ean_etykieta_status', 'ean_etykieta_uwagi'], ['SD']),
    (['ean_karton_status', 'ean_karton_uwagi'], ['SD']),
    (['etykieta_umk_status', 'etykieta_umk_uwagi'], ['SD']),
    (['planned_yield_kg', 'planned_yield_takty'], ['PP', 'RD']),
    (['additional_samples_status', 'additional_samples_count', 'additional_samples_uwagi'], ['SD']),
]


def _lock_checklist_before_rows_to_department(form, user):
    """Poza własnym działem nadzorującym pola wiersza są tylko do odczytu -
    disabled=True sprawia, że Django ignoruje przesłaną wartość i przy
    zapisie zachowuje dotychczasową (patrz BaseForm._clean_fields), więc
    ograniczenie działa nawet gdyby ktoś ręcznie odblokował pole w
    przeglądarce. Administratorzy (is_staff) mogą edytować wszystko."""
    if user.is_staff:
        return
    dept = getattr(getattr(user, 'profile', None), 'department', '') or ''
    for field_names, allowed_depts in CHECKLIST_BEFORE_ROW_FIELDS:
        if dept in allowed_depts:
            continue
        for field_name in field_names:
            form.fields[field_name].disabled = True
    # Linia pakująca żyje na FirstProduction, nie ChecklistBefore - poza
    # CHECKLIST_BEFORE_ROW_FIELDS (ten mechanizm zakłada pola na cb, używane
    # też do wykrycia potwierdzenia działu - patrz CHECKLIST_BEFORE_DEPT_
    # STATUS_FIELDS/_stamp_checklist_before_confirmation), więc blokowana
    # osobno. Uzupełnia wyłącznie SC.
    if dept != 'SC':
        form.fields['packaging_line'].disabled = True


# Działy, których potwierdzenie (imię i nazwisko osoby zapisującej) trafia
# do ChecklistBefore.confirm_* i do sekcji "Potwierdzenia" w PDF Etapu I.
CHECKLIST_BEFORE_CONFIRM_DEPTS = {
    'RD': 'confirm_rd', 'SD': 'confirm_sd', 'SC': 'confirm_sc',
    'QA': 'confirm_qa', 'QL': 'confirm_ql', 'TE': 'confirm_te', 'PP': 'confirm_pp',
    'CE': 'confirm_ce',
}

# Dla każdego działu - pola "status" wierszy, za które ten dział odpowiada
# (patrz CHECKLIST_BEFORE_ROW_FIELDS), używane wyłącznie do wykrycia, czy
# administrator (patrz niżej) faktycznie wypełnił dany wiersz w tym zapisie.
CHECKLIST_BEFORE_DEPT_STATUS_FIELDS = {}
for _field_names, _allowed_depts in CHECKLIST_BEFORE_ROW_FIELDS:
    for _dept in _allowed_depts:
        CHECKLIST_BEFORE_DEPT_STATUS_FIELDS.setdefault(_dept, []).append(_field_names[0])

# Wszystkie pola Tak/Nie/Nie dotyczy checklisty przed produkcją - zatwierdzenie
# (patrz checklist_before) jest możliwe dopiero, gdy każde z nich ma wybraną
# wartość (nie '-' / puste).
CHECKLIST_BEFORE_STATUS_FIELDS = [
    'order_updated_status', 'pwpr_status', 'pwpr_manual_status', 'analysis_form_status', 'zero_sample_status',
    'production_card_status', 'machine_suitable_production_status', 'machine_suitable_packaging_status',
    'packaging_layout_status',
    'collective_label_status', 'date_format_status', 'bom_set_status',
    'ean_etykieta_status', 'ean_karton_status', 'etykieta_umk_status', 'additional_samples_status',
]


def _checklist_before_progress(cb, prod=None):
    """Ile pozycji checklisty przed produkcją ma już jakąkolwiek odpowiedź
    (Tak/Nie/Nie dotyczy) na ile w ogóle istnieje - pokazywane w panelu
    szczegółów produkcji jako "X/Y zatwierdzonych" zamiast pojedynczych
    wartości pól (patrz production_detail.html). Linia pakująca liczy się do
    Y tak samo jak w _checklist_before_fully_filled, mimo że żyje na
    FirstProduction, nie na cb."""
    total = len(CHECKLIST_BEFORE_STATUS_FIELDS) + 1
    filled = sum(1 for f in CHECKLIST_BEFORE_STATUS_FIELDS if getattr(cb, f, ''))
    if prod is not None and prod.packaging_line:
        filled += 1
    return filled, total


def _checklist_before_fully_filled(cb, prod=None):
    """Linia pakująca (prod.packaging_line) jest też wymagana do
    zatwierdzenia Etapu II, mimo że żyje na FirstProduction, nie na cb -
    stąd osobny parametr zamiast CHECKLIST_BEFORE_STATUS_FIELDS."""
    if prod is not None and not prod.packaging_line:
        return False
    return all(getattr(cb, f, '') for f in CHECKLIST_BEFORE_STATUS_FIELDS)


def _can_accept_etap2(user):
    """Zatwierdzenie Etapu II (przycisk "Zatwierdź Etap II", nie samo
    zapisanie roboczej checklisty) jest dostępne dla działów R&D i PP - to
    oni decydują o gotowości do produkcji. Zapisywanie roboczej checklisty
    (poszczególne wiersze) pozostaje ograniczone per-dział jak dotychczas
    (patrz _lock_checklist_before_rows_to_department)."""
    if user.is_staff:
        return True
    dept = getattr(getattr(user, 'profile', None), 'department', '') or ''
    return dept in ('RD', 'PP')


def _stamp_checklist_before_confirmation(cb, user):
    """Osoba, która zapisuje checklistę, "potwierdza" swój dział - imię i
    nazwisko trafia automatycznie do pola confirm_<dział> (bez ręcznego
    wpisywania), pokazywane potem w PDF Etapu I.

    Administratorzy (is_staff) nie mają własnego działu nadzorującego, a
    dzięki obejściu blokady wierszy (patrz _lock_checklist_before_rows_to_
    department) mogą w jednym zapisie wypełnić wiersze kilku działów - dla
    nich potwierdzenie jest więc zaciągane dla każdego działu, którego
    wiersz(e) mają już wypełnioną wartość, a które nie mają jeszcze
    potwierdzenia (zamiast pozostawać puste, bo admin nie należy do
    żadnego z nich)."""
    if user.is_staff:
        for confirm_dept, field_name in CHECKLIST_BEFORE_CONFIRM_DEPTS.items():
            if getattr(cb, field_name):
                continue
            status_fields = CHECKLIST_BEFORE_DEPT_STATUS_FIELDS.get(confirm_dept, [])
            if any(getattr(cb, f, '') for f in status_fields):
                setattr(cb, field_name, user.get_full_name() or user.username)
        return
    dept = getattr(getattr(user, 'profile', None), 'department', '') or ''
    field_name = CHECKLIST_BEFORE_CONFIRM_DEPTS.get(dept)
    if field_name:
        setattr(cb, field_name, user.get_full_name() or user.username)


@login_required
def checklist_before(request, pk):
    prod     = get_object_or_404(FirstProduction, pk=pk)
    instance = getattr(prod, 'checklist_before', None)
    can_accept = _can_accept_etap2(request.user)
    cb_locked = bool(instance and instance.completed_at)

    if request.method == 'POST' and cb_locked:
        messages.error(
            request,
            'Checklista przed produkcją została już zatwierdzona - ponowna edycja '
            'jest możliwa tylko po skierowaniu produkcji do korekty na tym etapie.',
        )
        return redirect('checklist_before', pk=pk)

    form = ChecklistBeforeForm(instance=instance, initial={'packaging_line': prod.packaging_line})
    _lock_checklist_before_rows_to_department(form, request.user)
    if request.method == 'POST':
        if 'complete' in request.POST and not can_accept:
            messages.error(request, 'Zatwierdzenie Etapu II jest dostępne tylko dla działów R&D i PP.')
            return redirect('checklist_before', pk=pk)
        # initial musi odzwierciedlać stan w bazie tak samo jak przy GET (wyżej) -
        # dla pola zablokowanego (dział inny niż SC) Django czyta wartość z
        # initial, ignorując POST, więc bez tego każdy zapis przez nie-SC
        # zerowałby już zapisaną linię pakującą.
        form = ChecklistBeforeForm(request.POST, instance=instance,
                                    initial={'packaging_line': prod.packaging_line})
        _lock_checklist_before_rows_to_department(form, request.user)
        if form.is_valid():
            cb = form.save(commit=False)
            cb.production = prod
            # Linia pakująca to pole FirstProduction, nie ChecklistBefore -
            # zapisywana na produkcji. Musi być ustawiona przed sprawdzeniem
            # _checklist_before_fully_filled - ono też ją wymaga (patrz tam).
            prod.packaging_line = form.cleaned_data.get('packaging_line', '')
            _stamp_checklist_before_confirmation(cb, request.user)
            # EAN - karton ma sens tylko, gdy jest etykieta na karton zbiorczy
            # - wiersz jest wtedy ukrywany w UI (patrz checklist_before.html),
            # a tutaj wymuszane "nie dotyczy" niezależnie od tego, co faktycznie
            # przyszło w POST (także gdy ktoś ominąłby ukrycie w przeglądarce).
            # Po stemplowaniu potwierdzeń - to wymuszenie nie jest "wypełnieniem
            # wiersza" przez żaden dział i nie powinno fałszywie potwierdzać SD.
            if cb.collective_label_status != 'tak':
                cb.ean_karton_status = 'nd'
            if 'complete' in request.POST and not _checklist_before_fully_filled(cb, prod):
                messages.error(
                    request,
                    'Zatwierdzenie Etapu II jest możliwe dopiero po uzupełnieniu '
                    'wszystkich pól Tak/Nie/Nie dotyczy checklisty oraz linii pakującej.',
                )
                return redirect('checklist_before', pk=pk)
            if 'complete' in request.POST:
                cb.completed_at = timezone.now()
                prod.status = 'etap1'
            prod.save()
            cb.save()
            messages.success(request, 'Checklista przed produkcją zapisana.')
            return redirect('production_detail', pk=pk)

    if cb_locked:
        _disable_all_fields(form)

    cb_complete = bool(instance) and _checklist_before_fully_filled(instance, prod)

    return render(request, 'productions/checklist_before.html', {
        'form': form, 'production': prod, 'can_accept_etap2': can_accept, 'cb_locked': cb_locked,
        'cb_complete': cb_complete,
    })


# ──────────────────────────────────────────────
# Etap II – pomocnicza funkcja
# ──────────────────────────────────────────────

def _get_or_create_checklist_after(prod):
    cb = getattr(prod, 'checklist_before', None)
    instance = getattr(prod, 'checklist_after', None)
    if instance is None:
        instance = ChecklistAfter(
            production=prod,
            production_date=prod.data_produkcji,
            packaging_line=prod.packaging_line or '',
            yield_kg=cb.planned_yield_kg if cb else '',
            yield_takty=cb.planned_yield_takty if cb else '',
            # Liczba UMK do śluzy pochodzi z Etapu I ("Wymagane dodatkowe
            # próbki dla klienta? Ilość:") - nie jest już wpisywana ręcznie
            # w Etapie III.
            umk_count=cb.additional_samples_count if cb else '',
            umk_uwagi=cb.additional_samples_uwagi if cb else '',
        )
        instance.save()
    else:
        update_fields = []
        if instance.production_date is None and prod.data_produkcji:
            instance.production_date = prod.data_produkcji
            update_fields.append('production_date')
        if not instance.packaging_line and prod.packaging_line:
            instance.packaging_line = prod.packaging_line
            update_fields.append('packaging_line')
        if cb:
            if not instance.yield_kg and cb.planned_yield_kg:
                instance.yield_kg = cb.planned_yield_kg
                update_fields.append('yield_kg')
            if not instance.yield_takty and cb.planned_yield_takty:
                instance.yield_takty = cb.planned_yield_takty
                update_fields.append('yield_takty')
            if not instance.umk_count and cb.additional_samples_count:
                instance.umk_count = cb.additional_samples_count
                update_fields.append('umk_count')
            if not instance.umk_uwagi and cb.additional_samples_uwagi:
                instance.umk_uwagi = cb.additional_samples_uwagi
                update_fields.append('umk_uwagi')
        if update_fields:
            instance.save(update_fields=update_fields)
    return instance


def _etap2_fully_done(prod):
    """Dla powiązanej sensoryki i WSZYSTKICH jej powiązanych pakowań (patrz
    linked_packaging_set - jedna sensoryka może mieć ich wiele) Etap II jest
    ukończony tylko wtedy, gdy checklista każdej ze stron jest zamknięta -
    nie można przejść do Etapu III jednej strony, gdy którakolwiek inna wciąż
    czeka na swoją checklistę."""
    ca = getattr(prod, 'checklist_after', None)
    if not ca or not ca.completed_at:
        return False
    if prod.linked_production:
        linked_ca = getattr(prod.linked_production, 'checklist_after', None)
        if not linked_ca or not linked_ca.completed_at:
            return False
    for linked in prod.linked_packaging_set.all():
        linked_ca = getattr(linked, 'checklist_after', None)
        if not linked_ca or not linked_ca.completed_at:
            return False
    return True


def _all_sig_fields(prod):
    """8 ról z odręcznym podpisem (canvas) - bez Sprzedaży Lubeck, która
    dokumentuje obecność zdjęciem, nie podpisem (patrz _sl_photo_field)."""
    return [
        ('R&D', 'sig_rd', prod.person_rd),
        ('SC',  'sig_sc', prod.person_sc),
        ('QL',  'sig_ql', prod.person_ql),
        ('QA',  'sig_qa', prod.person_qa),
        ('SD',  'sig_sd', prod.person_sd),
        ('PP',  'sig_pp', prod.person_pp),
        ('CE',  'sig_ce', prod.person_ce),
        ('PT',  'sig_te', prod.person_te),
    ]


def _sl_photo_field(prod):
    """Sprzedaż Lubeck - jedyna rola dokumentowana zdjęciem zamiast
    odręcznego podpisu. Zwraca (rola, nazwa_pola, osoba) tak jak
    _all_sig_fields, żeby dało się użyć tego samego wzorca w widokach."""
    return ('Sprzedaż Lubeck', 'photo_sl', prod.person_sl)


# Każdy etap ma inny zestaw ról do podpisu - dobierany razem z zespołem na
# tej samej checkliście (patrz SENSORY_TEAM_FIELD_DEPTS/
# PACKAGING_TEAM_FIELD_DEPTS w forms.py). Sprzedaż Lubeck jest wspólna dla
# obu etapów, dokumentowana zdjęciem (patrz _sl_photo_field), nie tutaj.
SENSORY_SIG_FIELDS = [
    ('SD', 'sig_sd', 'person_sd'),
    ('QA', 'sig_qa', 'person_qa'),
    ('R&D', 'sig_rd', 'person_rd'),
    ('PT', 'sig_te', 'person_te'),
    ('CE', 'sig_ce', 'person_ce'),
]
PACKAGING_SIG_FIELDS = [
    ('SD', 'sig_sd', 'person_sd'),
    ('PP', 'sig_pp', 'person_pp'),
    ('QA', 'sig_qa', 'person_qa'),
    ('QL', 'sig_ql', 'person_ql'),
    ('CE', 'sig_ce', 'person_ce'),
]

# Dwie nadrzędne pozycje checklisty pakowania (patrz PackagingItem.
# ITEM_CHOICES - to pierwsze dwa wiersze) - reszta listy nie pokazuje się,
# dopóki obie nie są "tak" (patrz _packaging_gate_ok, szablon
# checklist_after_packaging.html). Dopóki tak nie jest, można skierować do
# korekty (patrz PackagingCorrection w models.py).
PACKAGING_GATE_ITEMS = ('zgodny_wzorcowa', 'zgodny_protokol')


def _packaging_gate_ok(status_by_item):
    return all(status_by_item.get(key) == 'tak' for key in PACKAGING_GATE_ITEMS)


def _sensory_gate_ok(status_by_param):
    """Checklista sensoryczna nie ma odpowiednika 2 nadrzędnych pozycji
    pakowania - wszystkie 7 parametrów (patrz SensoryParam.PARAM_CHOICES) są
    równorzędne, więc bramką jest KAŻDY z nich. "Nie dotyczy" jest legalną
    odpowiedzią końcową (w przeciwieństwie do pakowania, gdzie bramką są 2
    zawsze-wymagane pozycje), więc blokuje tylko jawne "nie"."""
    return all(status != 'nie' for status in status_by_param.values())


def _stage_sig_fields(prod, role_defs):
    return [(role, sig_field, person_field, getattr(prod, person_field))
            for role, sig_field, person_field in role_defs]


def _sig_status(instance, all_sigs):
    """Lista (rola, osoba, czy_podpisano) do pokazania statusu podpisów -
    jeden tablet, każdy może podpisać dowolną rolę (patrz
    checklist_after_sensory/checklist_after_packaging)."""
    return [(role, person, bool(getattr(instance, sig_field)))
            for role, sig_field, person_field, person in all_sigs if person is not None]


_SENSORY_TEAM_FIELDS = ('person_sd', 'person_qa', 'person_rd', 'person_te', 'person_ce', 'person_sl')
_PACKAGING_TEAM_FIELDS = ('person_sd', 'person_pp', 'person_qa', 'person_ql', 'person_ce')


def _apply_team_selection(prod, form, field_names):
    """Formularz checklisty sensoryki/pakowania wybiera zespół, ale
    person_* żyją na FirstProduction, nie ChecklistAfter - trzeba je
    ręcznie przepisać z cleaned_data na produkcję i zapisać osobno."""
    changed = False
    for field_name in field_names:
        if field_name not in form.cleaned_data:
            continue
        value = form.cleaned_data[field_name]
        if getattr(prod, field_name) != value:
            setattr(prod, field_name, value)
            changed = True
    if changed:
        prod.save(update_fields=list(field_names))


def _apply_packaging_team_selection(prod, form):
    """Jak _apply_team_selection, ale pola zespołu pakowania są tri-state
    (_PersonOrNAField w forms.py) - cleaned_data to None (nierozstrzygnięte,
    "---"), 'na' (jawnie nie dotyczy) albo User (przypisana osoba) - trzeba
    to rozbić na dwa pola modelu: person_* i PACKAGING_TEAM_NA_FIELDS[...]."""
    changed = []
    for person_field, na_field in PACKAGING_TEAM_NA_FIELDS.items():
        if person_field not in form.cleaned_data:
            continue
        value = form.cleaned_data[person_field]
        new_person = value if value not in (None, 'na') else None
        new_na = value == 'na'
        if getattr(prod, person_field) != new_person:
            setattr(prod, person_field, new_person)
            changed.append(person_field)
        if getattr(prod, na_field) != new_na:
            setattr(prod, na_field, new_na)
            changed.append(na_field)
    if changed:
        prod.save(update_fields=changed)


def _packaging_signatures_resolved(form, ca):
    """Przed zatwierdzeniem pakowania (patrz _can_accept_packaging_stage)
    każda z 5 ról zespołu pakowania (PACKAGING_SIG_FIELDS) musi być jawnie
    rozstrzygnięta - przypisana osoba, która złożyła podpis, albo jawne "nie
    dotyczy" - inaczej nie przepuszcza zatwierdzenia."""
    for role, sig_field, person_field in PACKAGING_SIG_FIELDS:
        value = form.cleaned_data.get(person_field)
        if value == 'na':
            continue
        if not value or not getattr(ca, sig_field):
            return False
    return True


def _packaging_sig_status(prod, instance):
    """Status wszystkich 5 ról zespołu pakowania do pokazania na stronie -
    inaczej niż _sig_status (sensoryka), pokazuje też role bez przypisanej
    osoby ("---") i jawne "nie dotyczy", żeby było widać, co jeszcze blokuje
    zatwierdzenie (patrz _packaging_signatures_resolved)."""
    result = []
    for role, sig_field, person_field in PACKAGING_SIG_FIELDS:
        person = getattr(prod, person_field)
        if getattr(prod, PACKAGING_TEAM_NA_FIELDS[person_field], False):
            result.append((role, None, 'na'))
        elif person is None:
            result.append((role, None, 'unassigned'))
        elif getattr(instance, sig_field):
            result.append((role, person, 'signed'))
        else:
            result.append((role, person, 'unsigned'))
    return result


def _can_accept_stage(user, prod):
    """Zatwierdzenie checklisty sensoryki/pakowania (przejście do kolejnego
    etapu - przyciski "next"/"complete") jest dostępne tylko dla osoby
    wskazanej jako akceptująca tę produkcję (FirstProduction.acceptor) -
    zapisywanie roboczej checklisty pozostaje dostępne dla każdego (z
    zachowaniem blokad pól wg działu, patrz _lock_team_fields_to_department
    w forms.py)."""
    if user.is_staff:
        return True
    return bool(prod.acceptor_id) and prod.acceptor_id == user.pk


def _can_accept_sensory_stage(user, prod):
    """Zatwierdzenie sensoryki i przejście do pakowania (Etap III, przycisk
    "next") jest dodatkowo dostępne dla działu R&D - koordynuje cały zespół
    pierwszej produkcji i może samodzielnie przesunąć ją dalej. Pakowanie ma
    własny, szerszy zestaw uprawnień - patrz _can_accept_packaging_stage."""
    if _can_accept_stage(user, prod):
        return True
    dept = getattr(getattr(user, 'profile', None), 'department', '') or ''
    return dept == 'RD'


def _can_accept_packaging_stage(user, prod):
    """Zatwierdzenie pakowania (Etap III, przycisk "complete") jest dostępne
    wyłącznie dla działów PP, CE i SD (plus admin) - inaczej niż sensoryka,
    osoba akceptująca produkcję (acceptor) NIE ma tu już wyjątku, jeśli nie
    należy do jednego z tych działów."""
    if user.is_staff:
        return True
    dept = getattr(getattr(user, 'profile', None), 'department', '') or ''
    return dept in ('PP', 'CE', 'SD')


# Etap II krok 1 – sensoryczne
@login_required
def checklist_after(request, pk):
    prod = get_object_or_404(FirstProduction, pk=pk)
    if prod.skips_sensory:
        # Produkcja "tylko pakowanie" nie ma własnego etapu sensorycznego -
        # sensoryka jest pomijana i nie bierze udziału w tym procesie.
        return redirect('checklist_after_packaging', pk=pk)
    return redirect('checklist_after_sensory', pk=pk)


def _disable_all_fields(form):
    for field in form.fields.values():
        field.disabled = True


def _can_view_sensory_checklist(user):
    """Checklista sensoryki jest dostępna tylko dla działów należących do
    zespołu sensoryki (patrz SENSORY_TEAM_FIELD_DEPTS) - nie dla każdego
    zalogowanego użytkownika."""
    if user.is_staff:
        return True
    dept = getattr(getattr(user, 'profile', None), 'department', '') or ''
    return dept in SENSORY_TEAM_FIELD_DEPTS.values()


def _can_view_packaging_checklist(user):
    """Checklista pakowania jest dostępna tylko dla działów należących do
    zespołu pakowania (patrz PACKAGING_TEAM_FIELD_DEPTS) - plus R&D, który
    koordynuje cały zespół pierwszej produkcji i może zaakceptować sensorykę
    prowadząc od razu do pakowania (patrz _can_accept_sensory_stage)."""
    if user.is_staff:
        return True
    dept = getattr(getattr(user, 'profile', None), 'department', '') or ''
    return dept in PACKAGING_TEAM_FIELD_DEPTS.values() or dept == 'RD'


# Etykiety wierszy checklisty przed produkcją (Etap II) - używane wyłącznie
# do złożenia kolumny "Requirements" na checklistach sensoryki/pakowania
# (Etap III), żeby zespół widział uwagi wpisane wcześniej, bez przypisywania
# ich do konkretnego wiersza (patrz _checklist_before_requirements niżej).
CHECKLIST_BEFORE_UWAGI_LABELS = [
    ('Zlecenie produkcyjne zaktualizowane', 'order_updated_uwagi'),
    ('Znak „PWPR”', 'pwpr_uwagi'),
    ('Uwaga ustaw PWPR ręcznie (w przypadku odroczenia produkcji)', 'pwpr_manual_uwagi'),
    ('Czy jest próbka zerowa?', 'zero_sample_uwagi'),
    ('Czy jest karta produkcyjna?', 'production_card_uwagi'),
    ('Czy maszyna produkcyjna jest przystosowana do wymogów technologicznych?', 'machine_suitable_production_uwagi'),
    ('Czy maszyna pakująca jest przystosowana do wymogów technologicznych?', 'machine_suitable_packaging_uwagi'),
    ('Layout opakowania', 'packaging_layout_uwagi'),
    ('Etykieta UMK - SAP', 'etykieta_umk_uwagi'),
    ('Format daty i poprawność daty', 'date_format_uwagi'),
    ('Czy jest założony BOM?', 'bom_set_uwagi'),
    ('EAN - etykieta', 'ean_etykieta_uwagi'),
    ('EAN - karton', 'ean_karton_uwagi'),
    ('Etykieta na karton zbiorczy', 'collective_label_uwagi'),
    ('Wymagane dodatkowe próbki dla klienta?', 'additional_samples_uwagi'),
]


def _checklist_before_requirements(cb):
    if not cb:
        return []
    return [(label, getattr(cb, field)) for label, field in CHECKLIST_BEFORE_UWAGI_LABELS if getattr(cb, field, '')]


@login_required
def checklist_after_sensory(request, pk):
    prod = get_object_or_404(FirstProduction, pk=pk)
    if not _can_view_sensory_checklist(request.user):
        messages.error(
            request,
            'Checklista sensoryki jest dostępna tylko dla działów należących do zespołu sensoryki.',
        )
        return redirect('production_detail', pk=pk)
    if prod.skips_sensory:
        return redirect('checklist_after_packaging', pk=pk)

    instance = _get_or_create_checklist_after(prod)
    sensory_locked = bool(instance.sensory_completed_at)

    # Oznaczenie korekty jako wykonanej - niezależna akcja, dostępna nawet
    # gdy sensoryka jest już zablokowana (patrz niżej), tak samo jak w
    # pakowaniu (patrz checklist_after_packaging).
    if request.method == 'POST' and 'resolve_correction' in request.POST:
        correction = get_object_or_404(
            SensoryCorrection, pk=request.POST['resolve_correction'], checklist=instance,
        )
        if not correction.resolved_at:
            resolution_note = request.POST.get('resolution_note', '').strip()
            if not resolution_note:
                messages.error(request, 'Podaj, co zostało zrobione, żeby oznaczyć korektę jako wykonaną.')
                return redirect('checklist_after_sensory', pk=pk)
            correction.resolution_note = resolution_note
            correction.resolved_at = timezone.now()
            correction.resolved_by = request.user
            correction.save(update_fields=['resolution_note', 'resolved_at', 'resolved_by'])
            _notify_safely(_send_sensory_correction_resolved_email, prod, correction, request.user)
            messages.success(request, 'Korekta oznaczona jako wykonana - wysłano mail do zespołu.')
        return redirect('checklist_after_sensory', pk=pk)

    if request.method == 'POST' and sensory_locked:
        messages.error(
            request,
            'Sensoryka została już raz uzupełniona i zaakceptowana - ponowna edycja '
            'jest możliwa tylko po skierowaniu produkcji do korekty na tym etapie.',
        )
        return redirect('checklist_after_sensory', pk=pk)

    all_sigs = _stage_sig_fields(prod, SENSORY_SIG_FIELDS)

    sensory_fs = SensoryParamFormSet(queryset=instance.sensory_params.all(), prefix='sensory')
    form = ChecklistAfterSensoryForm(instance=instance, production=prod)
    can_accept_stage = _can_accept_sensory_stage(request.user, prod)

    if request.method == 'POST':
        if 'next' in request.POST and not can_accept_stage:
            if not prod.acceptor_id:
                messages.error(
                    request,
                    'Nie wskazano osoby akceptującej tę produkcję - uzupełnij pole "Osoba akceptująca" '
                    'w edycji produkcji, zanim checklista zostanie zatwierdzona.',
                )
            else:
                messages.error(
                    request,
                    f'Tylko {prod.acceptor.get_full_name()} (osoba akceptująca tę produkcję) albo dział '
                    'R&D może zatwierdzić tę checklistę i przejść dalej.',
                )
            return redirect('checklist_after_sensory', pk=pk)
        form       = ChecklistAfterSensoryForm(request.POST, request.FILES, instance=instance,
                                                production=prod)
        sensory_fs = SensoryParamFormSet(request.POST, queryset=instance.sensory_params.all(), prefix='sensory')
        if form.is_valid() and sensory_fs.is_valid():
            ca = form.save(commit=False)
            ca.production = prod
            status_by_param = {f.instance.param: f.cleaned_data.get('status') for f in sensory_fs.forms}
            gate_ok = _sensory_gate_ok(status_by_param)
            ca.save()
            sensory_fs.save()
            _apply_team_selection(prod, form, _SENSORY_TEAM_FIELDS)

            if 'send_to_correction' in request.POST:
                if gate_ok:
                    messages.info(request, 'Żaden parametr nie jest na "Nie" - nie trzeba kierować do korekty.')
                else:
                    uwagi_by_param = {f.instance.param: f.cleaned_data.get('uwagi') for f in sensory_fs.forms}
                    param_labels = dict(SensoryParam.PARAM_CHOICES)
                    nie_params = [key for key, status in status_by_param.items() if status == 'nie']
                    note = '\n'.join(
                        f'{param_labels[key]}: {uwagi_by_param.get(key) or "(brak uwag)"}'
                        for key in nie_params
                    )
                    SensoryCorrection.objects.create(checklist=instance, created_by=request.user, note=note)
                    messages.warning(
                        request,
                        'Produkcja skierowana do korekty - po naprawieniu kliknij "Korekta wykonana" '
                        'w rejestrze uwag powyżej.',
                    )
                return redirect('checklist_after_sensory', pk=pk)

            if 'next' in request.POST and not gate_ok:
                messages.error(
                    request,
                    'Zatwierdzenie jest możliwe dopiero po poprawieniu parametrów oznaczonych "Nie" '
                    '(albo skierowaniu produkcji do korekty, jeśli potrzeba czasu na poprawę).',
                )
                return redirect('checklist_after_sensory', pk=pk)
            if 'next' in request.POST and not all(p.status for p in instance.sensory_params.all()):
                messages.error(
                    request,
                    'Zatwierdzenie jest możliwe dopiero po uzupełnieniu pola Tak/Nie/Nie dotyczy '
                    'dla każdego parametru sensorycznego.',
                )
                return redirect('checklist_after_sensory', pk=pk)
            if 'next' in request.POST:
                ca.sensory_completed_at = timezone.now()
                ca.save(update_fields=['sensory_completed_at'])
                _notify_safely(_send_sensory_accepted_email, prod, ca)
                if prod.is_sensory_only:
                    # Brak własnego etapu pakowania - sensoryka kończy Etap II
                    # tej produkcji (pakowanie realizuje powiązane zlecenie).
                    ca.completed_at = timezone.now()
                    ca.save(update_fields=['completed_at'])
                    prod.status = 'etap2'
                    prod.save()
                    messages.success(request, 'Parametry sensoryczne zaakceptowane. Etap III zatwierdzony.')
                    return redirect('production_detail', pk=pk)
                messages.success(request, 'Parametry sensoryczne zaakceptowane.')
                return redirect('checklist_after_packaging', pk=pk)
            messages.success(request, 'Parametry sensoryczne zapisane.')
            return redirect('checklist_after_sensory', pk=pk)

    if sensory_locked:
        _disable_all_fields(form)
        for f in sensory_fs.forms:
            _disable_all_fields(f)

    link_form = None
    if prod.is_sensory_only:
        link_form = LinkPackagingForm(production=prod)

    return render(request, 'productions/checklist_after_sensory.html', {
        'form': form,
        'sensory_fs': sensory_fs,
        'production': prod,
        'checklist': instance,
        'sensory_locked': sensory_locked,
        'can_accept_stage': can_accept_stage,
        'team_sig_fields': all_sigs,
        'sig_status': _sig_status(instance, all_sigs),
        'sl_field': _sl_photo_field(prod),
        'link_form': link_form,
        'requirements': _checklist_before_requirements(getattr(prod, 'checklist_before', None)),
        'gate_ok': _sensory_gate_ok({sp.param: sp.status for sp in instance.sensory_params.all()}),
        'corrections': instance.sensory_corrections.all(),
        'step': 1,
    })


def _link_redirect_target(request, prod, default_view_name):
    """Zarówno checklista sensoryczna, jak i formularz edycji produkcji mają
    ten sam formularz powiązania z pakowaniem - po zapisaniu wracamy tam,
    skąd przyszło żądanie, a nie zawsze na checklistę."""
    next_url = request.POST.get('next', '')
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect(default_view_name, pk=prod.pk)


# Pola FirstProduction współdzielone przez powiązaną parę sensoryka/pakowanie -
# to w praktyce jedna produkcja/jeden zespół/jeden termin, tylko rozdzielona na
# dwa zlecenia SAP. Nie kopiujemy sap_zlecenie/sap_material/product_name/scope
# (te są różne dla każdej strony z definicji) ani fert_number (istotne tylko
# dla pakowania).
_SHARED_PRODUCTION_FIELDS = [
    'data_produkcji', 'zmiany', 'layout', 'typ_produkcji', 'komentarz',
    'packaging_line', 'rd_number', 'recipe', 'crm_project_nr',
    'person_rd', 'person_sc', 'person_ql', 'person_qa',
    'person_sd', 'person_pp', 'person_ce', 'person_te', 'person_sl', 'acceptor',
]

# Pola ChecklistBefore kopiowane razem z powiązaniem (bez pk/production/
# znaczników czasu - te muszą zostać własne dla docelowej produkcji).
_CHECKLIST_BEFORE_SKIP_FIELDS = {'id', 'production', 'completed_at', 'created_at', 'updated_at'}


def _copy_shared_production_data(source, target):
    """Powiązana para sensoryka/pakowanie jest w praktyce jedną produkcją -
    przy łączeniu kopiujemy na nowo powiązane zlecenie współdzielone dane
    (szczegóły, zespół, checklistę Etapu I) ze zlecenia źródłowego, żeby nie
    trzeba było wpisywać tych samych informacji dwa razy."""
    for field in _SHARED_PRODUCTION_FIELDS:
        setattr(target, field, getattr(source, field))
    target.save(update_fields=_SHARED_PRODUCTION_FIELDS)

    source_cb = getattr(source, 'checklist_before', None)
    if source_cb is None:
        return
    target_cb = getattr(target, 'checklist_before', None) or ChecklistBefore(production=target)
    for field in ChecklistBefore._meta.fields:
        if field.name not in _CHECKLIST_BEFORE_SKIP_FIELDS:
            setattr(target_cb, field.name, getattr(source_cb, field.name))
    target_cb.production = target
    target_cb.save()


@login_required
@require_POST
def link_packaging_production(request, pk):
    """Powiąż produkcję "tylko sensoryka" ze zleceniem "tylko pakowanie" po
    numerze zlecenia SAP - checklisty obu stron stają się widoczne wzajemnie.
    Jedna sensoryka może mieć wiele powiązanych pakowań (patrz
    FirstProduction.linked_packaging_set) - to pakowanie zawsze wskazuje
    dokładnie jedną sensorykę, więc tylko ono zapisuje linked_production/
    linked_at/linked_by; sensoryka sama tych pól u siebie nie ustawia, co
    pozwala jej mieć ich wiele naraz bez utraty wcześniejszych powiązań."""
    prod = get_object_or_404(FirstProduction, pk=pk)
    if not prod.is_sensory_only:
        messages.error(request, 'Powiązanie pakowni jest dostępne tylko dla produkcji „tylko sensoryka".')
        return _link_redirect_target(request, prod, 'checklist_after_sensory')

    form = LinkPackagingForm(request.POST, production=prod)
    if form.is_valid():
        packaging_prod = form.cleaned_data['packaging_production']
        packaging_prod.linked_production = prod
        packaging_prod.linked_at = timezone.now()
        packaging_prod.linked_by = request.user
        packaging_prod.save(update_fields=['linked_production', 'linked_at', 'linked_by'])
        _copy_shared_production_data(prod, packaging_prod)
        messages.success(
            request,
            f'Powiązano z pakowaniem „{packaging_prod.product_name}" '
            f'(zlecenie SAP {packaging_prod.sap_zlecenie or "–"}) - dane szczegółowe '
            f'i checklista Etapu II zostały skopiowane.',
        )
    else:
        messages.error(request, 'Nie udało się powiązać - wybierz zlecenie pakowania z listy.')
    return _link_redirect_target(request, prod, 'checklist_after_sensory')


@login_required
@require_POST
def unlink_production(request, pk):
    """pk to zawsze produkcja "tylko pakowanie" (linked_production żyje po
    jej stronie, patrz link_packaging_production) - wywoływane zarówno z jej
    własnej strony, jak i z listy powiązanych pakowań na stronie sensoryki
    (patrz checklist_after_sensory.html/production_form.html)."""
    prod = get_object_or_404(FirstProduction, pk=pk)
    prod.linked_production = None
    prod.linked_at = None
    prod.linked_by = None
    prod.save(update_fields=['linked_production', 'linked_at', 'linked_by'])
    messages.success(request, 'Powiązanie zostało usunięte.')
    default_view = 'checklist_after_packaging' if prod.is_packaging_only else 'checklist_after_sensory'
    return _link_redirect_target(request, prod, default_view)


# Etap II krok 2 – pakowanie
@login_required
def checklist_after_packaging(request, pk):
    prod = get_object_or_404(FirstProduction, pk=pk)
    if not _can_view_packaging_checklist(request.user):
        messages.error(
            request,
            'Checklista pakowania jest dostępna tylko dla działów należących do zespołu pakowania.',
        )
        return redirect('production_detail', pk=pk)
    if prod.is_sensory_only:
        return redirect('checklist_after_sensory', pk=pk)

    instance = _get_or_create_checklist_after(prod)
    packaging_locked = bool(instance.completed_at)

    # Oznaczenie korekty jako wykonanej - niezależna akcja księgowa (nie
    # dotyczy samej checklisty), dostępna nawet gdy pakowanie jest już
    # zablokowane (patrz niżej).
    if request.method == 'POST' and 'resolve_correction' in request.POST:
        next_url = request.POST.get('next', '')
        correction = get_object_or_404(
            PackagingCorrection, pk=request.POST['resolve_correction'], checklist=instance,
        )
        if not correction.resolved_at:
            resolution_note = request.POST.get('resolution_note', '').strip()
            if not resolution_note:
                messages.error(request, 'Podaj, co zostało zrobione, żeby oznaczyć korektę jako wykonaną.')
                return redirect(f"{reverse('checklist_after_packaging', args=[pk])}{'?next=' + next_url if next_url else ''}")
            correction.resolution_note = resolution_note
            correction.resolved_at = timezone.now()
            correction.resolved_by = request.user
            correction.save(update_fields=['resolution_note', 'resolved_at', 'resolved_by'])
            _notify_safely(_send_packaging_correction_resolved_email, prod, correction, request.user)
            messages.success(request, 'Korekta oznaczona jako wykonana - wysłano mail do zespołu.')
        return redirect(f"{reverse('checklist_after_packaging', args=[pk])}{'?next=' + next_url if next_url else ''}")

    if request.method == 'POST' and packaging_locked:
        messages.error(
            request,
            'Pakowanie zostało już raz uzupełnione i zaakceptowane - ponowna edycja '
            'jest możliwa tylko po skierowaniu produkcji do korekty na tym etapie.',
        )
        return redirect('checklist_after_packaging', pk=pk)

    packaging_fs = PackagingItemFormSet(queryset=instance.packaging_items.all(), prefix='packaging')
    form = ChecklistAfterPackagingForm(instance=instance, production=prod)
    # Dostępne też ze strony powiązanej produkcji sensorycznej ("Pakowanie
    # (powiązane zlecenie)") - next pozwala po zatwierdzeniu wrócić tam,
    # skąd użytkownik faktycznie przyszedł, a nie zawsze na tę (pakującą)
    # produkcję.
    next_url = request.GET.get('next', '')

    all_sigs = _stage_sig_fields(prod, PACKAGING_SIG_FIELDS)
    # Wiersz zostaje w liście dopóki dany dział jeszcze się nie podpisał -
    # nawet zanim ktokolwiek wybierze osobę w "Zespole" (pole podpisu ma się
    # pojawić od razu po wyborze, patrz JS w _sig_canvas_js.html, a nie
    # dopiero po zapisaniu formularza).
    unsigned = [(role, fname, pfield, person) for role, fname, pfield, person in all_sigs
                if not getattr(instance, fname)]
    can_accept_stage = _can_accept_packaging_stage(request.user, prod)

    if request.method == 'POST':
        next_url = request.POST.get('next', '')
        if 'complete' in request.POST and not can_accept_stage:
            messages.error(
                request,
                'Zatwierdzenie pakowania jest dostępne tylko dla osoby akceptującej tę produkcję '
                'albo dla działów PP, CE i SD.',
            )
            return redirect(f"{reverse('checklist_after_packaging', args=[pk])}{'?next=' + next_url if next_url else ''}")
        form         = ChecklistAfterPackagingForm(request.POST, request.FILES, instance=instance,
                                                     production=prod)
        packaging_fs = PackagingItemFormSet(request.POST, request.FILES, queryset=instance.packaging_items.all(), prefix='packaging')
        if form.is_valid() and packaging_fs.is_valid():
            ca = form.save(commit=False)
            gate_status = {f.instance.item: f.cleaned_data.get('status') for f in packaging_fs.forms}
            gate_ok = _packaging_gate_ok(gate_status)
            if 'send_to_correction' in request.POST and gate_ok:
                messages.info(
                    request,
                    'Obie nadrzędne pozycje są już na "tak" - nie trzeba kierować do korekty.',
                )
                return redirect(f"{reverse('checklist_after_packaging', args=[pk])}{'?next=' + next_url if next_url else ''}")
            if 'complete' in request.POST and not gate_ok:
                messages.error(
                    request,
                    'Zatwierdzenie jest możliwe dopiero po uzupełnieniu "Tak" dla obu nadrzędnych '
                    'pozycji (zgodność z próbką wzorcową i z protokołem analizy).',
                )
                return redirect(f"{reverse('checklist_after_packaging', args=[pk])}{'?next=' + next_url if next_url else ''}")
            if 'complete' in request.POST and not all(
                f.cleaned_data.get('status') for f in packaging_fs.forms
            ):
                messages.error(
                    request,
                    'Zatwierdzenie jest możliwe dopiero po uzupełnieniu pola Tak/Nie/Nie dotyczy '
                    'dla każdej pozycji pakowania.',
                )
                return redirect(f"{reverse('checklist_after_packaging', args=[pk])}{'?next=' + next_url if next_url else ''}")
            if 'complete' in request.POST and not _packaging_signatures_resolved(form, ca):
                messages.error(
                    request,
                    'Zatwierdzenie pakowania wymaga podpisu albo jawnego oznaczenia "Nie dotyczy" '
                    'dla każdej roli zespołu (SD, PP, QA, QL, CE).',
                )
                return redirect(f"{reverse('checklist_after_packaging', args=[pk])}{'?next=' + next_url if next_url else ''}")
            if 'complete' in request.POST:
                ca.completed_at = timezone.now()
                prod.status = 'etap2'
                prod.save()
            ca.save()
            packaging_fs.save()
            _apply_packaging_team_selection(prod, form)

            if 'send_to_correction' in request.POST:
                uwagi_by_item = {f.instance.item: f.cleaned_data.get('uwagi') for f in packaging_fs.forms}
                item_labels = dict(PackagingItem.ITEM_CHOICES)
                note = '\n'.join(
                    f'{item_labels[key]}: {gate_status.get(key) or "–"} - {uwagi_by_item.get(key) or "(brak uwag)"}'
                    for key in PACKAGING_GATE_ITEMS
                )
                PackagingCorrection.objects.create(checklist=instance, created_by=request.user, note=note)
                messages.warning(
                    request,
                    'Produkcja skierowana do korekty - po naprawieniu kliknij "Korekta wykonana" '
                    'w rejestrze uwag powyżej.',
                )
                return redirect(f"{reverse('checklist_after_packaging', args=[pk])}{'?next=' + next_url if next_url else ''}")

            # Etap pakowania nie generuje już własnego maila - jego treść
            # trafia dodatkowo do końcowego maila ze zwolnieniem (Etap III).
            messages.success(request, 'Etap III zatwierdzony.' if 'complete' in request.POST else 'Checklista pakowania zapisana.')
            if 'complete' in request.POST:
                return _link_redirect_target(request, prod, 'production_detail')
            return redirect(f"{reverse('checklist_after_packaging', args=[pk])}{'?next=' + next_url if next_url else ''}")

    linked_sensory = None
    if prod.is_packaging_only and prod.linked_production:
        linked_ca = getattr(prod.linked_production, 'checklist_after', None)
        linked_sensory = {
            'production': prod.linked_production,
            'checklist': linked_ca,
            'sensory_params': linked_ca.sensory_params.all() if linked_ca else [],
        }

    if packaging_locked:
        _disable_all_fields(form)
        for f in packaging_fs.forms:
            _disable_all_fields(f)

    packaging_sig_status = _packaging_sig_status(prod, instance)
    packaging_signatures_resolved = all(state in ('na', 'signed') for _, _, state in packaging_sig_status)
    gate_status = {pi.item: pi.status for pi in instance.packaging_items.all()}
    gate_ok = _packaging_gate_ok(gate_status)

    return render(request, 'productions/checklist_after_packaging.html', {
        'form': form,
        'packaging_fs': packaging_fs,
        'production': prod,
        'checklist': instance,
        'unsigned_sig_fields': unsigned,
        'all_sig_fields': all_sigs,
        'packaging_sig_status': packaging_sig_status,
        'packaging_signatures_resolved': packaging_signatures_resolved,
        'linked_sensory': linked_sensory,
        'can_accept_stage': can_accept_stage,
        'packaging_locked': packaging_locked,
        'requirements': _checklist_before_requirements(getattr(prod, 'checklist_before', None)),
        'gate_item_keys': PACKAGING_GATE_ITEMS,
        'gate_ok': gate_ok,
        'corrections': instance.packaging_corrections.all(),
        'step': 2,
        'next_url': next_url,
    })


# ──────────────────────────────────────────────
# Etap III – Decyzja SD (Akceptacja / Akceptacja warunkowa / Do korekty)
#            oraz zwolnienie do sprzedaży
# ──────────────────────────────────────────────

def _linked_target_for_stage(prod, stage):
    """Dla powiązanej pary sensoryka/pakowanie dane danego etapu (sensoryczne
    albo pakowania) fizycznie żyją na tej z dwóch produkcji, która faktycznie
    go wykonuje - dla produkcji "tylko sensoryka" to parametry sensoryczne są
    u niej, ale pozycje pakowania są u powiązanej produkcji "tylko
    pakowanie" (i odwrotnie). Zwraca właściwą produkcję do zresetowania.

    Sensoryka może mieć wiele powiązanych pakowań (patrz linked_packaging_set) -
    gdy jest ich więcej niż jedno, wywołujący musi sam wskazać, które (patrz
    ChecklistAfterAcceptanceForm.correction_packaging_target w forms.py oraz
    release_production w tym pliku) - tu obsługiwany jest tylko jednoznaczny
    przypadek (brak albo dokładnie jedno powiązane pakowanie)."""
    if stage == 'packaging' and prod.is_sensory_only:
        targets = prod.linked_packaging_set.all()
        if targets.count() == 1:
            return targets.first()
        return prod
    if stage == 'sensory' and prod.is_packaging_only and prod.linked_production:
        return prod.linked_production
    return prod


def _can_release(user):
    """Etap IV (Zwolnienie do produkcji - decyzja SD) jest dostępny tylko
    dla działu SD - grupy, która faktycznie zwalnia produkcję."""
    if user.is_staff:
        return True
    dept = getattr(getattr(user, 'profile', None), 'department', '') or ''
    return dept == 'SD'


def _can_fill_post_release(user):
    """Etap V (Zwolnienie do sprzedaży, po Etapie IV) jest niezależnym,
    opcjonalnym krokiem wypełnianym wyłącznie przez Sprzedaż (SD)."""
    if user.is_staff:
        return True
    dept = getattr(getattr(user, 'profile', None), 'department', '') or ''
    return dept == 'SD'


@login_required
def release_production(request, pk):
    prod = get_object_or_404(FirstProduction, pk=pk)
    if not _can_release(request.user):
        messages.error(
            request,
            'Etap IV (Zwolnienie do produkcji) jest dostępny '
            'tylko dla działu SD.',
        )
        return redirect('production_detail', pk=pk)
    instance = _get_or_create_checklist_after(prod)
    if not _etap2_fully_done(prod):
        messages.error(
            request,
            'Etap IV jest dostępny dopiero po ukończeniu checklisty Etapu III - '
            'dla powiązanej pary sensoryka/pakowanie obu stron.',
        )
        return redirect('production_detail', pk=pk)
    form = ChecklistAfterAcceptanceForm(instance=instance, production=prod)

    if request.method == 'POST':
        form = ChecklistAfterAcceptanceForm(request.POST, request.FILES, instance=instance, production=prod)
        if form.is_valid():
            ca = form.save(commit=False)
            ca.production = prod
            decision = ca.decision

            if decision == 'correction':
                ca.final_acceptance = False
                stage = ca.correction_return_stage
                picked_target = form.cleaned_data.get('correction_packaging_target')
                reset_prod = picked_target if (stage == 'packaging' and picked_target) \
                    else _linked_target_for_stage(prod, stage)
                reset_ca = _get_or_create_checklist_after(reset_prod)
                if stage == 'sensory':
                    reset_ca.sensory_params.all().update(status='', uwagi='', korekta='', kto='', kiedy='')
                    # Odblokowuje dokładnie jedno kolejne uzupełnienie
                    # sensoryki - po nim checklist_after_sensory zablokuje
                    # edycję ponownie (patrz sensory_completed_at).
                    reset_ca.sensory_completed_at = None
                elif stage == 'packaging':
                    reset_ca.packaging_items.all().update(status='', uwagi='', korekta='', kto='', kiedy='')
                reset_ca.completed_at = None
                reset_ca.final_acceptance = False
                # Dla produkcji niepowiązanej (albo korekty własnej strony)
                # ca i reset_ca to ten sam wiersz - jeden save() wystarczy.
                # Dla powiązanej pary tylko strona wskazana w "Powrót do
                # etapu" traci ukończenie Etapu II (jej dane trzeba
                # poprawić) - druga strona (ta, z której wysłano decyzję)
                # ma Etap II nadal ukończony i nie powinna tracić tego
                # statusu, inaczej po poprawieniu tylko wskazanej strony
                # przycisk zwolnienia by się nie pokazał, dopóki ta druga,
                # wcale niekorygowana strona nie zostałaby zatwierdzona
                # jeszcze raz.
                if reset_ca.pk == ca.pk:
                    ca.save(update_fields=['final_acceptance', 'completed_at', 'sensory_completed_at'])
                else:
                    ca.save(update_fields=['final_acceptance'])
                    reset_ca.save(update_fields=['completed_at', 'final_acceptance', 'sensory_completed_at'])
                prod.status = 'etap2'
                prod.save()
                if reset_prod.pk != prod.pk:
                    reset_prod.status = 'etap2'
                    reset_prod.save(update_fields=['status'])
                messages.warning(
                    request,
                    'Produkcja skierowana do korekty - checklista wybranego etapu '
                    'została zresetowana, a zespół powiadomiony mailem.',
                )
                _notify_safely(_send_correction_email, prod, ca)
            else:
                ca.final_acceptance = True
                ca.acceptance_date = ca.acceptance_date or timezone.localdate()
                ca.save()
                prod.status = 'zwolniona'
                prod.save()
                if prod.linked_production:
                    linked = prod.linked_production
                    linked_ca = _get_or_create_checklist_after(linked)
                    linked_ca.final_acceptance = True
                    linked_ca.acceptance_date = ca.acceptance_date
                    linked_ca.save(update_fields=['final_acceptance', 'acceptance_date'])
                    linked.status = 'zwolniona'
                    linked.save(update_fields=['status'])
                messages.success(request, f'Produkcja „{prod.product_name}" zwolniona do sprzedaży.')
                _notify_safely(_send_release_email, prod, ca)
            return redirect('production_detail', pk=pk)

    # podpisy zespołu do podglądu
    ca = instance
    signed = []
    for role, fname, person in _all_sig_fields(prod):
        if person and getattr(ca, fname):
            signed.append((role, fname, person, getattr(ca, fname)))
    sl_role, sl_fname, sl_person = _sl_photo_field(prod)
    sl_photo = getattr(ca, sl_fname) if sl_person and getattr(ca, sl_fname) else None

    return render(request, 'productions/checklist_after_acceptance.html', {
        'form': form,
        'production': prod,
        'checklist': instance,
        'signed_team': signed,
        'sl_role': sl_role,
        'sl_person': sl_person,
        'sl_photo': sl_photo,
        'step': 3,
    })


@login_required
def post_release_checklist(request, pk):
    """Etap V - Zwolnienie do sprzedaży, po Etapie IV. Niezależny i
    opcjonalny - nie blokuje ani nie jest blokowany przez żaden inny etap,
    dostępny dopiero po Zwolnieniu (status 'zwolniona'), wypełniany
    wyłącznie przez Sprzedaż (SD)."""
    prod = get_object_or_404(FirstProduction, pk=pk)
    if not _can_fill_post_release(request.user):
        messages.error(
            request,
            'Etap V (Zwolnienie do sprzedaży) jest dostępny tylko dla działu SD.',
        )
        return redirect('production_detail', pk=pk)
    if prod.status != 'zwolniona':
        messages.error(
            request,
            'Etap V jest dostępny dopiero po ukończeniu Etapu IV (Zwolnienie do produkcji).',
        )
        return redirect('production_detail', pk=pk)

    instance = getattr(prod, 'post_release_checklist', None)
    form = PostReleaseChecklistForm(instance=instance)

    if request.method == 'POST':
        form = PostReleaseChecklistForm(request.POST, instance=instance)
        if form.is_valid():
            pr = form.save(commit=False)
            pr.production = prod
            pr.completed_at = timezone.now()
            pr.completed_by = request.user
            pr.save()
            messages.success(request, 'Zwolnienie do sprzedaży zapisane.')
            _notify_safely(_send_post_release_email, prod, pr, request.user)
            return redirect('production_detail', pk=pk)

    return render(request, 'productions/post_release_checklist.html', {
        'form': form, 'production': prod, 'checklist': instance,
    })


@login_required
@require_POST
def production_delete(request, pk):
    if not request.user.is_staff:
        messages.error(request, 'Brak uprawnień do usunięcia rekordu.')
        return redirect('production_detail', pk=pk)
    prod = get_object_or_404(FirstProduction, pk=pk)
    name = prod.product_name
    prod.delete()
    messages.success(request, f'Produkcja „{name}" została usunięta.')
    return redirect('dashboard')


# ──────────────────────────────────────────────
# Galeria zdjęć
# ──────────────────────────────────────────────

@login_required
def photo_gallery(request):
    """Galeria wszystkich zdjęć zapisanych w aplikacji - wpis powstaje w
    chwili zapisu zdjęcia (patrz _archive_production_photo w models.py), więc
    obejmuje też zdjęcia z produkcji, które zostały później usunięte."""
    photos = ProductionPhoto.objects.select_related('production')

    kind = request.GET.get('kind', '')
    if kind:
        photos = photos.filter(kind=kind)
    year = request.GET.get('year', '')
    if year.isdigit():
        photos = photos.filter(production_date__year=int(year))
    query = request.GET.get('q', '').strip()
    if query:
        photos = photos.filter(
            Q(sap_zlecenie__icontains=query) | Q(product_name__icontains=query)
        )

    page = Paginator(photos, 48).get_page(request.GET.get('page'))
    return render(request, 'productions/photo_gallery.html', {
        'page': page,
        'current_kind': kind,
        'current_year': year,
        'current_q': query,
        'kind_choices': ProductionPhoto.KIND_CHOICES,
        'years': sorted(
            {d.year for d in ProductionPhoto.objects.exclude(production_date=None)
                                              .values_list('production_date', flat=True)},
            reverse=True,
        ),
    })


@require_POST
@login_required
def gallery_photo_delete(request, pk):
    """Jedyny sposób na trwałe usunięcie zdjęcia z galerii - tylko admin."""
    if not request.user.is_staff:
        messages.error(request, 'Usuwanie zdjęć z galerii jest dostępne tylko dla administratora.')
        return redirect('photo_gallery')
    photo = get_object_or_404(ProductionPhoto, pk=pk)
    name = photo.image.name
    photo.delete()
    try:
        default_storage.delete(name)
    except Exception:
        logger.warning('Nie udało się usunąć pliku %s z dysku (wpis w galerii już usunięty).', name)
    messages.success(request, 'Zdjęcie zostało usunięte z galerii.')
    return redirect(request.META.get('HTTP_REFERER') or 'photo_gallery')


# ──────────────────────────────────────────────
# Email
# ──────────────────────────────────────────────

@login_required
@require_POST
def send_production_email(request, pk):
    prod = get_object_or_404(FirstProduction, pk=pk)

    subject = f'[FirstTrack] Pierwsza produkcja: {prod.product_name} – {prod.data_produkcji or "data TBD"}'
    body    = _build_email_body(prod)

    recipients = set()
    email = prod.acceptor_email or (prod.acceptor.email if prod.acceptor else '')
    if email:
        recipients.add(email)

    # Stała pula adresów – zawsze przy pierwszej produkcji (zarządzanie → adresy email)
    recipients.update(_notification_pool_emails())

    # Reszta zespołu przypisanego do tej konkretnej produkcji
    team_fields = [
        'person_rd', 'person_sc', 'person_ql', 'person_qa',
        'person_sd', 'person_pp', 'person_ce', 'person_te', 'person_sl',
    ]
    for field in team_fields:
        person = getattr(prod, field)
        if person and person.email:
            recipients.add(person.email)

    recipients = sorted(recipients)

    if not _bulk_emails_enabled():
        EmailLog.objects.create(
            production=prod, recipient=', '.join(recipients), subject=subject, body=body,
            success=True, skipped=True,
            error_msg='Wysyłka do grupy mailowej wyłączona (tryb testowy) - mail nie został wysłany.',
        )
        messages.info(
            request,
            'Wysyłka maili do grupy mailowej jest wyłączona (tryb testowy) - mail nie został wysłany. '
            'Włącz ją w Ustawieniach (Zarządzanie → Adresy email).',
        )
        return redirect('production_detail', pk=pk)

    success = True
    error_msg = ''
    try:
        send_mail(subject=subject, message=body,
                  from_email=settings.DEFAULT_FROM_EMAIL,
                  recipient_list=recipients, fail_silently=False)
    except Exception as e:
        success = False
        error_msg = str(e)
        logger.error('Błąd wysyłki maila: %s', e)

    EmailLog.objects.create(
        production=prod, recipient=', '.join(recipients),
        subject=subject, body=body, success=success, error_msg=error_msg,
    )

    if success:
        prod.email_sent = True
        prod.email_sent_at = timezone.now()
        prod.save()
        messages.success(request, f'Mail wysłany do: {", ".join(recipients)}')
    else:
        messages.error(request, f'Błąd wysyłki: {error_msg}')

    return redirect('production_detail', pk=pk)


def _build_email_body(prod: FirstProduction) -> str:
    def name(user):
        return user.get_full_name() if user else '–'

    lines = [
        f'Pierwsza produkcja: {prod.product_name}',
        f'Zlecenie SAP:      {prod.sap_zlecenie or "–"}',
        f'Nr materiału SAP:  {prod.sap_material or "–"}',
        f'Data produkcji:    {prod.data_produkcji or "–"}',
        f'Typ produkcji:     {prod.typ_produkcji or "–"}',
        f'Layout:            {prod.layout or "–"}',
        f'Zmiany:            {prod.zmiany or "–"}',
        f'Linia pakująca:    {prod.packaging_line or "–"}',
        '',
        f'Osoba SD:          {name(prod.person_sd)}',
        f'Akceptujący:       {name(prod.acceptor)}',
        '',
        'Zespół:',
        f'  R&D: {name(prod.person_rd)}',
        f'  SC:  {name(prod.person_sc)}',
        f'  QA:  {name(prod.person_qa)}',
        f'  PP:  {name(prod.person_pp)}',
        f'  CE:  {name(prod.person_ce)}',
        '',
        '-- FirstTrack, H. & J. Brüggen KG --',
    ]
    return '\n'.join(lines)


def _notify_new_productions(productions):
    """Mail do stałej puli adresów o nowo dodanych produkcjach – trzeba
    uzupełnić dane oraz przypisać zespoły na zbliżające się produkcje."""
    productions = list(productions)
    if not productions:
        return

    recipients = sorted(_notification_pool_emails())
    if not recipients:
        return

    subject = (
        f'[FirstTrack] Nowa produkcja do uzupełnienia: {productions[0].product_name}'
        if len(productions) == 1
        else f'[FirstTrack] Nowe produkcje do uzupełnienia ({len(productions)})'
    )

    def col(value, width):
        text = str(value) if value else '–'
        return text[:width].ljust(width)

    header = f'{col("Zlecenie SAP", 14)}{col("Nr materiału", 14)}{col("Produkt", 40)}{col("Data produkcji", 16)}'
    rows = [
        f'{col(p.sap_zlecenie, 14)}{col(p.sap_material, 14)}{col(p.product_name, 40)}{col(p.data_produkcji, 16)}'
        for p in productions
    ]

    lines = [
        'W systemie FirstTrack dodano nowe pierwsze produkcje.',
        'Uzupełnij brakujące dane oraz przypisz zespoły na zbliżające się produkcje.',
        '',
        header,
        '-' * len(header),
        *rows,
        '',
        f'Otwórz aplikację: {settings.FIRSTTRACK_APP_URL}',
        '',
        '-- FirstTrack, H. & J. Brüggen KG --',
    ]
    body = '\n'.join(lines)

    if not _bulk_emails_enabled():
        for p in productions:
            EmailLog.objects.create(
                production=p, recipient=', '.join(recipients), subject=subject, body=body,
                success=True, skipped=True,
                error_msg='Wysyłka do grupy mailowej wyłączona (tryb testowy) - mail nie został wysłany.',
            )
        return

    success = True
    error_msg = ''
    try:
        send_mail(subject=subject, message=body,
                  from_email=settings.DEFAULT_FROM_EMAIL,
                  recipient_list=recipients, fail_silently=False)
    except Exception as e:
        success = False
        error_msg = str(e)
        logger.error('Błąd wysyłki maila o nowych produkcjach: %s', e)

    for p in productions:
        EmailLog.objects.create(
            production=p, recipient=', '.join(recipients),
            subject=subject, body=body, success=success, error_msg=error_msg,
        )


def _production_team_recipients(prod):
    """Stała pula adresów + osoby przypisane do zespołu tej konkretnej produkcji."""
    recipients = _notification_pool_emails()
    team_fields = [
        'person_rd', 'person_sc', 'person_ql', 'person_qa',
        'person_sd', 'person_pp', 'person_ce', 'person_te', 'person_sl',
    ]
    for field in team_fields:
        person = getattr(prod, field)
        if person and person.email:
            recipients.add(person.email)
    return sorted(recipients)


def _bulk_emails_enabled():
    """Globalny przełącznik (Ustawienia → Adresy email) - wyłączony w trybie
    testowym, żeby nie zalewać prawdziwych adresów mailami przy testowaniu
    aplikacji. Nie dotyczy przycisku "Wyślij testowy mail" (to świadoma,
    pojedyncza akcja administratora, ma działać niezależnie od trybu)."""
    return EmailSettings.get_solo().bulk_emails_enabled


def _notification_pool_emails():
    """Pula odbiorców zbiorczych powiadomień e-mail: stała lista adresów z
    Zarządzania (NotificationRecipient, "Adresy email") ORAZ adresy wszystkich
    aktywnych kont w aplikacji - poza tymi, które administrator jawnie
    wykluczył z tej puli (UserProfile.notify_in_pool=False, patrz
    Użytkownicy)."""
    recipients = set(
        NotificationRecipient.objects.filter(active=True).values_list('email', flat=True)
    )
    recipients.update(
        User.objects.filter(is_active=True, profile__notify_in_pool=True)
                    .exclude(email='')
                    .values_list('email', flat=True)
    )
    return recipients


def _send_and_log(prod, subject, body, recipients, email_message=None):
    """Wysyła maila (plain-text albo gotowy EmailMessage z załącznikami) i zawsze
    zapisuje próbę w EmailLog, niezależnie od wyniku."""
    if not _bulk_emails_enabled():
        EmailLog.objects.create(
            production=prod, recipient=', '.join(recipients), subject=subject, body=body,
            success=True, skipped=True,
            error_msg='Wysyłka do grupy mailowej wyłączona (tryb testowy) - mail nie został wysłany.',
        )
        return True

    success = True
    error_msg = ''
    try:
        if email_message is not None:
            email_message.send(fail_silently=False)
        else:
            send_mail(subject=subject, message=body,
                      from_email=settings.DEFAULT_FROM_EMAIL,
                      recipient_list=recipients, fail_silently=False)
    except Exception as e:
        success = False
        error_msg = str(e)
        logger.error('Błąd wysyłki maila (%s): %s', subject, e)

    EmailLog.objects.create(
        production=prod, recipient=', '.join(recipients),
        subject=subject, body=body, success=success, error_msg=error_msg,
    )
    return success


def _notify_safely(send_fn, *args):
    """Wysyłka maila procesowego (akceptacja sensoryki, korekta, zwolnienie)
    nie może blokować zapisu checklisty - _send_and_log() sam w sobie już
    nie rzuca wyjątków przy błędzie wysyłki, ale budowanie treści/załączników
    maila (przed właściwym send()) już nie jest tak zabezpieczone. Bez tego
    każdy nieoczekiwany błąd w tej fazie (np. chwilowy problem z odczytem
    załącznika) kończył się błędem 500, mimo że dane checklisty i tak
    zostały już poprawnie zapisane w bazie."""
    try:
        send_fn(*args)
    except Exception:
        logger.exception(
            'Błąd przygotowania/wysyłki maila procesowego (%s) - checklista '
            'została zapisana mimo to.', getattr(send_fn, '__name__', send_fn),
        )


def _send_due_production_reminders():
    """Przypomnienie o produkcji zaplanowanej na dziś – wysyłane raz dziennie,
    przy pierwszym wejściu na dashboard po północy (bez potrzeby harmonogramu)."""
    today = timezone.localdate()
    due = (
        FirstProduction.objects
        .exclude(status='zwolniona')
        .filter(data_produkcji=today)
        .exclude(reminder_sent_at__date=today)
    )
    for prod in due:
        recipients = _production_team_recipients(prod)
        if not recipients:
            continue
        subject = f'[FirstTrack] Przypomnienie: dziś produkcja – {prod.product_name}'
        body = '\n'.join([
            f'Dziś ({today:%Y-%m-%d}) zaplanowana jest pierwsza produkcja:',
            '',
            f'Produkt:           {prod.product_name}',
            f'Zlecenie SAP:      {prod.sap_zlecenie or "–"}',
            f'Nr materiału SAP:  {prod.sap_material or "–"}',
            f'Linia pakująca:    {prod.packaging_line or "–"}',
            f'Zmiany:            {prod.zmiany or "–"}',
            '',
            f'Otwórz aplikację: {settings.FIRSTTRACK_APP_URL}',
            '',
            '-- FirstTrack, H. & J. Brüggen KG --',
        ])
        if _send_and_log(prod, subject, body, recipients):
            prod.reminder_sent_at = timezone.now()
            prod.save(update_fields=['reminder_sent_at'])


def _send_24h_before_production_reminders():
    """Przypomnienie 24h przed zaplanowaną produkcją - do całej puli mailowej
    (management → adresy email + zespół danej produkcji), z prośbą o
    uzupełnienie danych, jeśli nie zostały jeszcze uzupełnione. Osobne od
    _send_due_production_reminders() (przypomnienie w dniu produkcji) -
    każda produkcja może dostać oba, w różnym czasie."""
    tomorrow = timezone.localdate() + timezone.timedelta(days=1)
    due = (
        FirstProduction.objects
        .exclude(status='zwolniona')
        .filter(data_produkcji=tomorrow)
        .exclude(reminder_24h_sent_at__date=timezone.localdate())
    )
    for prod in due:
        recipients = _production_team_recipients(prod)
        if not recipients:
            continue
        subject = f'[FirstTrack] Za 24h produkcja – {prod.product_name}'
        body = '\n'.join([
            f'Za 24h ({tomorrow:%Y-%m-%d}) zaplanowana jest pierwsza produkcja:',
            '',
            f'Produkt:           {prod.product_name}',
            f'Zlecenie SAP:      {prod.sap_zlecenie or "–"}',
            f'Nr materiału SAP:  {prod.sap_material or "–"}',
            f'Linia pakująca:    {prod.packaging_line or "–"}',
            f'Zmiany:            {prod.zmiany or "–"}',
            '',
            'Jeśli dane tej produkcji (checklisty Etapu II/III) nie zostały jeszcze '
            'uzupełnione, prosimy o ich uzupełnienie przed produkcją.',
            '',
            f'Otwórz aplikację: {settings.FIRSTTRACK_APP_URL}',
            '',
            '-- FirstTrack, H. & J. Brüggen KG --',
        ])
        if _send_and_log(prod, subject, body, recipients):
            prod.reminder_24h_sent_at = timezone.now()
            prod.save(update_fields=['reminder_24h_sent_at'])


def _send_sensory_accepted_email(prod, ca):
    recipients = _production_team_recipients(prod)
    if not recipients:
        return
    signed = [
        (role, person.get_full_name() or person.username)
        for role, fname, person in _all_sig_fields(prod)
        if person and getattr(ca, fname)
    ]
    signed_lines = [f'  {role}: {name}' for role, name in signed] or ['  (brak podpisów)']
    subject = f'[FirstTrack] Sensoryka zaakceptowana – {prod.product_name}'
    body = '\n'.join([
        f'Parametry sensoryczne dla produkcji „{prod.product_name}" zostały zaakceptowane.',
        f'Zlecenie SAP:      {prod.sap_zlecenie or "–"}',
        f'Nr materiału SAP:  {prod.sap_material or "–"}',
        'Receptura została zatwierdzona w gronie zespołu – zgoda na przejście do pakowania.',
        '',
        'Zespół, który zaakceptował:',
        *signed_lines,
        '',
        '-- FirstTrack, H. & J. Brüggen KG --',
    ])
    email = EmailMessage(subject=subject, body=body,
                         from_email=settings.DEFAULT_FROM_EMAIL, to=recipients)
    from .pdf_views import _build_sl_photo_attachment
    sl_attachment = _build_sl_photo_attachment(prod, ca)
    if sl_attachment:
        filename, data, mime = sl_attachment
        email.attach(f'Sprzedaz_Lubeck_{filename}', data, mime)
    _send_and_log(prod, subject, body, recipients, email_message=email)


def _packaging_accepted_lines(prod, ca):
    """Treść dawnego, samodzielnego maila o zaakceptowaniu pakowania - teraz
    dołączana jako fragment końcowego maila ze zwolnieniem (Etap III)."""
    signed = [
        (role, person.get_full_name() or person.username)
        for role, fname, person in _all_sig_fields(prod)
        if person and getattr(ca, fname)
    ]
    signed_lines = [f'  {role}: {name}' for role, name in signed] or ['  (brak podpisów)']
    return [
        f'Etap III (pakowanie) dla produkcji „{prod.product_name}" został zaakceptowany.',
        'Zespół, który zaakceptował pakowanie:',
        *signed_lines,
    ]


def _send_release_email(prod, ca):
    recipients = _production_team_recipients(prod)
    if not recipients:
        return

    subject = f'[FirstTrack] Zwolniona do sprzedaży – {prod.product_name}'
    body_lines = [
        f'Zamówienie „{prod.product_name}" (zlecenie SAP {prod.sap_zlecenie or "–"}, '
        f'nr materiału SAP {prod.sap_material or "–"}) zostało zwolnione do sprzedaży.',
        '',
    ]
    if ca.decision == 'conditional':
        body_lines += [
            'Akceptacja warunkowa - powód:',
            f'  {ca.conditional_comment or "–"}',
            '',
        ]
    body_lines += [
        *_packaging_accepted_lines(prod, ca),
        '',
        f'Liczba UMK do śluzy: {ca.umk_count or "–"}',
        f'Uwagi (UMK): {ca.umk_uwagi or "–"}',
        '',
        'W załączniku: checklista końcowa (PDF), zdjęcia z akceptacji oraz zdjęcie od Sprzedaży Lubeck.',
        '',
        '-- FirstTrack, H. & J. Brüggen KG --',
    ]
    body = '\n'.join(body_lines)

    email = EmailMessage(subject=subject, body=body,
                         from_email=settings.DEFAULT_FROM_EMAIL, to=recipients)
    try:
        from .pdf_views import _generate_pdf_etap3
        pdf_bytes = _generate_pdf_etap3(prod, ca)
        if pdf_bytes:
            email.attach(f'PP_{prod.sap_zlecenie}_Zwolnienie.pdf', pdf_bytes, 'application/pdf')
    except Exception as e:
        logger.error('Błąd generowania PDF do maila o zwolnieniu (mail zostanie wysłany bez PDF): %s', e)

    # Zdjęcia w PDF są zmniejszone do layoutu strony - dołączamy je też jako
    # osobne pliki, żeby dało się je otworzyć w pełnej rozdzielczości.
    # Dla powiązanej pary sensoryka/pakowanie _linked_checklist_data złącza
    # zdjęcia (akceptacji i zespołu) z obu stron w jeden mail.
    from .pdf_views import _linked_checklist_data
    linked_data = _linked_checklist_data(prod)
    for i, (filename, data, mime) in enumerate(linked_data['photo_attachments'], start=1):
        email.attach(f'Zdjecie_{i}_{filename}', data, mime)
    if linked_data['sl_photo_attachment']:
        filename, data, mime = linked_data['sl_photo_attachment']
        email.attach(f'Sprzedaz_Lubeck_{filename}', data, mime)

    _send_and_log(prod, subject, body, recipients, email_message=email)


def _send_correction_email(prod, ca):
    """Powiadamia zespół, że SD skierowało produkcję do korekty - wskazuje
    etap do powtórzenia i komentarz osoby akceptującej (checklista tego etapu
    została w tym samym kroku zresetowana)."""
    recipients = _production_team_recipients(prod)
    if not recipients:
        return
    stage_label = dict(ChecklistAfter.RETURN_STAGE_CHOICES).get(ca.correction_return_stage, '–')
    acceptor_name = prod.acceptor.get_full_name() if prod.acceptor else '–'
    subject = f'[FirstTrack] Do korekty ({stage_label}) – {prod.product_name}'
    body = '\n'.join([
        f'Produkcja „{prod.product_name}" (zlecenie SAP {prod.sap_zlecenie or "–"}, '
        f'nr materiału SAP {prod.sap_material or "–"}) została skierowana do korekty przez SD ({acceptor_name}).',
        f'Etap do powtórzenia: {stage_label}',
        f'Komentarz SD: {ca.correction_comment or "–"}',
        '',
        f'Checklista etapu „{stage_label}" została zresetowana - uzupełnij ją ponownie.',
        '',
        '-- FirstTrack, H. & J. Brüggen KG --',
    ])
    _send_and_log(prod, subject, body, recipients)


def _send_post_release_email(prod, pr, user):
    """Etap V - Zwolnienie do sprzedaży (patrz post_release_checklist w
    views.py). Niezależny od reszty procesu - informuje zespół o wyniku,
    nie zmienia statusu produkcji."""
    recipients = _production_team_recipients(prod)
    if not recipients:
        return
    status_labels = dict(ITEM_STATUS)
    final_labels = {'tak': 'Tak', 'nie': 'Nie'}
    subject = f'[FirstTrack] Zwolnienie do sprzedaży – {prod.product_name}'
    body = '\n'.join([
        f'Sprzedaż (SD) uzupełniła Zwolnienie do sprzedaży dla produkcji '
        f'„{prod.product_name}" (zlecenie SAP {prod.sap_zlecenie or "–"}).',
        '',
        f'Czy kartony są dostarczone do śluzy?: {status_labels.get(pr.sluza_status, "–")}',
        f'Finalna akceptacja?: {final_labels.get(pr.final_acceptance_status, "–")}',
        '',
        f'Zgłosił: {user.get_full_name() or user.username}',
        '',
        '-- FirstTrack, H. & J. Brüggen KG --',
    ])
    _send_and_log(prod, subject, body, recipients)


def _send_packaging_correction_resolved_email(prod, correction, user):
    """Checklista pakowania (Etap III) - po oznaczeniu korekty (dwie
    nadrzędne pozycje: zgodność z próbką wzorcową / protokołem analizy) jako
    wykonanej, informuje zespół, że problem został naprawiony i można to
    zweryfikować (patrz PackagingCorrection, checklist_after_packaging)."""
    recipients = _production_team_recipients(prod)
    if not recipients:
        return
    subject = f'[FirstTrack] Korekta wykonana (pakowanie) – {prod.product_name}'
    body = '\n'.join([
        f'Korekta zgłoszona podczas checklisty pakowania dla produkcji „{prod.product_name}" '
        f'(zlecenie SAP {prod.sap_zlecenie or "–"}) została oznaczona jako wykonana - można zweryfikować.',
        '',
        'Zgłoszony problem:',
        correction.note or '–',
        '',
        'Co zostało zrobione:',
        correction.resolution_note or '–',
        '',
        f'Wykonanie zgłosił: {user.get_full_name() or user.username}',
        '',
        '-- FirstTrack, H. & J. Brüggen KG --',
    ])
    _send_and_log(prod, subject, body, recipients)


def _send_sensory_correction_resolved_email(prod, correction, user):
    """Checklista sensoryczna (Etap III) - po oznaczeniu korekty (parametr(y)
    oznaczone "nie") jako wykonanej, informuje zespół, że problem został
    naprawiony i można to zweryfikować (patrz SensoryCorrection,
    checklist_after_sensory)."""
    recipients = _production_team_recipients(prod)
    if not recipients:
        return
    subject = f'[FirstTrack] Korekta wykonana (sensoryka) – {prod.product_name}'
    body = '\n'.join([
        f'Korekta zgłoszona podczas checklisty sensorycznej dla produkcji „{prod.product_name}" '
        f'(zlecenie SAP {prod.sap_zlecenie or "–"}) została oznaczona jako wykonana - można zweryfikować.',
        '',
        'Zgłoszony problem:',
        correction.note or '–',
        '',
        'Co zostało zrobione:',
        correction.resolution_note or '–',
        '',
        f'Wykonanie zgłosił: {user.get_full_name() or user.username}',
        '',
        '-- FirstTrack, H. & J. Brüggen KG --',
    ])
    _send_and_log(prod, subject, body, recipients)


# ══════════════════════════════════════════════
# Zarządzanie użytkownikami
# ══════════════════════════════════════════════

@login_required
def user_list(request):
    if not request.user.is_staff:
        messages.error(request, 'Brak uprawnień do panelu użytkowników - dostępny tylko dla roli Admin.')
        return redirect('dashboard')
    users = User.objects.select_related('profile').order_by(
        'profile__department', 'last_name', 'first_name'
    )
    # Grupuj po dziale
    by_dept = {}
    for u in users:
        dept = getattr(u, 'profile', None)
        dept_label = dept.get_department_display() if dept and dept.department else 'Brak działu'
        by_dept.setdefault(dept_label, []).append(u)

    return render(request, 'productions/user_list.html', {
        'users_by_dept': by_dept,
        'total': users.count(),
    })


def _create_user_account(cleaned):
    """Tworzy konto + profil na podstawie cleaned_data z UserCreateForm
    (albo równoważnego słownika, np. przy imporcie masowym z Excela)."""
    if cleaned['email']:
        username_base = cleaned['email'].split('@')[0].lower()
    else:
        # Email jest opcjonalny przy ręcznym tworzeniu konta - login trzeba
        # wtedy wyprowadzić z imienia i nazwiska. slugify() usuwa znaki
        # diakrytyczne/spacje, ale też każdy "." - stąd osobno na imię i
        # nazwisko, żeby zachować format "imie.nazwisko" jak przy loginach
        # wyprowadzonych z emaila.
        first_slug = slugify(cleaned['first_name'])
        last_slug = slugify(cleaned['last_name'])
        username_base = f'{first_slug}.{last_slug}' if last_slug else (first_slug or 'user')
    username = username_base
    counter = 1
    while User.objects.filter(username=username).exists():
        username = f'{username_base}{counter}'
        counter += 1

    user = User.objects.create_user(
        username=username,
        email=cleaned['email'],
        first_name=cleaned['first_name'],
        last_name=cleaned['last_name'],
    )
    # Konto startuje bez hasła - użytkownik ustawi je sam przy pierwszym
    # logowaniu (patrz login_view, stage='set_password').
    user.set_unusable_password()
    user.save()
    # `user.profile` (nie osobne `UserProfile.objects.get_or_create(...)`) -
    # sygnał post_save utworzył już profil i przy tym ustawił na `user`
    # cache relacji odwrotnej. Zapytanie przez osobny manager zwróciłoby ten
    # sam wiersz z bazy, ale jako INNY obiekt Python - `user.profile` zostałby
    # przy starym (puste dane) obiekcie w cache, więc np. w wynikach importu
    # masowego (ten sam `user` w pamięci przez cały request) numer chipu i
    # dział wyglądałyby na niewypełnione, mimo że w bazie są zapisane poprawnie.
    profile = user.profile
    profile.department = cleaned['department']
    profile.chip_number = cleaned['chip_number']
    profile.save()
    return user


def _update_user_account(user, cleaned):
    """Nadpisuje dane istniejącego konta (dopasowanego po emailu) wartościami
    z wiersza importu, żeby powtórny import tego samego arkusza aktualizował
    istniejące osoby, a nie wywalał się na 'ten adres email już istnieje'."""
    user.first_name = cleaned['first_name']
    user.last_name = cleaned['last_name']
    user.save()
    # get_or_create, nie `user.profile` - część starszych kont (z czasu przed
    # dodaniem modelu UserProfile) nie ma jeszcze wiersza profilu, więc samo
    # `user.profile` wywalałoby RelatedObjectDoesNotExist. `user` jest tu
    # świeżo pobrany w tym samym wywołaniu, więc problem stałego cache z
    # `_create_user_account` (patrz komentarz tam) nie ma zastosowania.
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.department = cleaned['department']
    profile.chip_number = cleaned['chip_number']
    profile.save()
    return user


@login_required
def user_create(request):
    if not request.user.is_staff:
        messages.error(request, 'Brak uprawnień do panelu użytkowników - dostępny tylko dla roli Admin.')
        return redirect('dashboard')
    form = UserCreateForm()
    if request.method == 'POST':
        form = UserCreateForm(request.POST)
        if form.is_valid():
            user = _create_user_account(form.cleaned_data)
            messages.success(request, f'Konto dla {user.get_full_name()} zostało utworzone.')
            return redirect('user_list')

    return render(request, 'productions/user_form.html', {
        'form': form, 'title': 'Nowe konto użytkownika', 'is_create': True,
    })


@login_required
def user_edit(request, pk):
    if not request.user.is_staff:
        messages.error(request, 'Brak uprawnień do panelu użytkowników - dostępny tylko dla roli Admin.')
        return redirect('dashboard')
    user = get_object_or_404(User, pk=pk)
    profile, _ = UserProfile.objects.get_or_create(user=user)

    initial = {
        'full_name':  f'{user.first_name} {user.last_name}'.strip(),
        'email':      user.email,
        'department': profile.department,
        'is_active':  user.is_active,
        'is_staff':   user.is_staff,
        'notify_in_pool': profile.notify_in_pool,
    }
    form = UserEditForm(initial=initial)

    if request.method == 'POST':
        form = UserEditForm(request.POST)
        if form.is_valid():
            d = form.cleaned_data
            user.first_name = d['first_name']
            user.last_name  = d['last_name']
            user.email      = d['email']
            user.is_active  = d['is_active']
            user.is_staff   = d['is_staff']
            user.save()
            profile.department = d['department']
            profile.notify_in_pool = d['notify_in_pool']
            profile.save()
            messages.success(request, f'Dane użytkownika {user.get_full_name()} zaktualizowane.')
            return redirect('user_list')

    return render(request, 'productions/user_form.html', {
        'form': form, 'edit_user': user, 'title': f'Edytuj: {user.get_full_name()}',
        'has_usable_password': user.has_usable_password(),
    })


@login_required
@require_POST
def user_delete(request, pk):
    if not request.user.is_staff:
        messages.error(request, 'Brak uprawnień do usunięcia konta.')
        return redirect('user_list')
    user = get_object_or_404(User, pk=pk)
    if user.pk == request.user.pk:
        messages.error(request, 'Nie można usunąć własnego konta.')
        return redirect('user_list')
    name = user.get_full_name() or user.username
    user.delete()
    messages.success(request, f'Konto „{name}" zostało usunięte.')
    return redirect('user_list')


@login_required
@require_POST
def user_reset_password(request, pk):
    """Zeruje hasło - przy najbliższym logowaniu (po podaniu poprawnego
    loginu) użytkownik ustawi nowe, tak jak za pierwszym razem. Na wypadek,
    gdyby ktoś zapomniał swojego hasła."""
    if not request.user.is_staff:
        messages.error(request, 'Brak uprawnień do zresetowania hasła.')
        return redirect('user_list')
    user = get_object_or_404(User, pk=pk)
    user.set_unusable_password()
    user.save(update_fields=['password'])
    messages.success(
        request,
        f'Hasło dla {user.get_full_name()} zostało zresetowane - '
        'ustawi nowe przy najbliższym logowaniu.',
    )
    return redirect('user_edit', pk=pk)


@login_required
def user_bulk_import(request):
    if not request.user.is_staff:
        messages.error(request, 'Brak uprawnień do panelu użytkowników - dostępny tylko dla roli Admin.')
        return redirect('dashboard')
    form = UserBulkImportForm()
    results = None

    if request.method == 'POST':
        form = UserBulkImportForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                results = _import_users_from_excel(request.FILES['excel_file'])
            except ExcelImportError as e:
                messages.error(request, str(e))
                results = None
            else:
                if results['created']:
                    messages.success(request, f"Utworzono {len(results['created'])} kont.")
                if results['updated']:
                    messages.success(request, f"Zaktualizowano {len(results['updated'])} istniejących kont.")
                if results['errors']:
                    messages.warning(request, f"Pominięto {len(results['errors'])} wierszy - patrz szczegóły poniżej.")
                if not results['created'] and not results['updated'] and not results['errors']:
                    messages.error(request, 'Plik nie zawierał żadnych wierszy z danymi.')

    return render(request, 'productions/user_bulk_import.html', {
        'form': form, 'results': results,
    })


def _dept_lookup():
    """Mapuje kod działu albo jego etykietę (bez rozróżniania wielkości liter)
    na kod działu, np. {'rd': 'RD', 'r&d': 'RD', 'sd': 'SD', ...}."""
    lookup = {}
    for code, label in DEPT_CHOICES:
        lookup[code.strip().lower()] = code
        lookup[label.strip().lower()] = code
    return lookup


def _normalize_chip_cell(value):
    """Excel często przechowuje numer chip jako liczbę (np. 4821.0) - trzeba
    go z powrotem dopełnić zerami do 5 cyfr, żeby np. "04821" nie stało się "4821"."""
    if value is None:
        return ''
    if isinstance(value, float):
        return f'{int(value):05d}'
    if isinstance(value, int):
        return f'{value:05d}'
    return str(value).strip()


class ExcelImportError(Exception):
    """Podnoszony, gdy plik Excel nie mógł zostać przetworzony - np. pakiet
    openpyxl nie jest zainstalowany na serwerze, albo plik nie jest
    poprawnym .xlsx. Importujemy openpyxl leniwie (nie na poziomie modułu),
    żeby brak tej biblioteki nie wywalał całej aplikacji przy starcie, tylko
    konkretną akcję importu."""


def _import_users_from_excel(excel_file):
    """Parsuje plik .xlsx (kolumny: Imię i nazwisko, Email, Dział, Numer chip)
    i tworzy konta wiersz po wierszu - błąd w jednym wierszu nie przerywa
    importu pozostałych. Kolejność kolumn wg nagłówka (niezależna od wielkości
    liter), z fallbackiem na pozycję A/B/C/D, jeśli nagłówek nie jest znany."""
    try:
        import openpyxl
    except ImportError as e:
        logger.error('openpyxl nie jest zainstalowany - nie można zaimportować użytkowników: %s', e)
        raise ExcelImportError(
            'Nie udało się przetworzyć pliku: biblioteka openpyxl nie jest zainstalowana na serwerze. '
            'Skontaktuj się z administratorem systemu.'
        ) from e

    created, updated, errors = [], [], []
    try:
        wb = openpyxl.load_workbook(excel_file, data_only=True)
    except Exception as e:
        logger.error('Błąd wczytywania pliku Excel: %s', e, exc_info=True)
        raise ExcelImportError(
            'Nie udało się wczytać pliku - sprawdź, czy to poprawny plik .xlsx.'
        ) from e
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return {'created': created, 'updated': updated, 'errors': errors}

    header = [str(c or '').strip().lower() for c in rows[0]]
    col_map = {'imię i nazwisko': 0, 'imie i nazwisko': 0, 'email': 1, 'dział': 2, 'dzial': 2, 'numer chip': 3}
    idx = {'name': 0, 'email': 1, 'dept': 2, 'chip': 3}
    if any(h in col_map for h in header):
        for h_i, h in enumerate(header):
            if h in ('imię i nazwisko', 'imie i nazwisko'):
                idx['name'] = h_i
            elif h == 'email':
                idx['email'] = h_i
            elif h in ('dział', 'dzial'):
                idx['dept'] = h_i
            elif h == 'numer chip':
                idx['chip'] = h_i
        data_rows = rows[1:]
    else:
        data_rows = rows

    dept_lookup = _dept_lookup()
    for row_num, row in enumerate(data_rows, start=2):
        if not any(row):
            continue
        try:
            full_name = str(row[idx['name']] or '').strip()
            email = str(row[idx['email']] or '').strip()
            dept_raw = str(row[idx['dept']] or '').strip()
            chip = _normalize_chip_cell(row[idx['chip']])

            dept_code = dept_lookup.get(dept_raw.lower())
            if not dept_code:
                errors.append({'row': row_num, 'reason': f'Nieznany dział: „{dept_raw}".'})
                continue

            # Dopasowanie po emailu - jeśli konto już istnieje, wiersz
            # aktualizuje je, a nie wywala się na "email już istnieje" (co
            # pozwala uruchamiać ten sam arkusz wielokrotnie, np. po
            # poprawkach albo dopisaniu nowych osób).
            existing_user = User.objects.filter(email=email).first()
            form = UserImportRowForm(data={
                'full_name': full_name, 'email': email,
                'department': dept_code, 'chip_number': chip,
            }, existing_user=existing_user)
            if form.is_valid():
                if existing_user:
                    updated.append(_update_user_account(existing_user, form.cleaned_data))
                else:
                    created.append(_create_user_account(form.cleaned_data))
            else:
                reason = '; '.join(f'{f}: {"; ".join(e)}' for f, e in form.errors.items())
                errors.append({'row': row_num, 'reason': reason})
        except IndexError:
            errors.append({'row': row_num, 'reason': 'Wiersz ma mniej kolumn niż wymagane.'})
        except Exception as e:
            # Jeden zły wiersz (np. nieoczekiwany format komórki, konflikt w
            # bazie) nie może przerwać importu pozostałych wierszy.
            logger.error('Błąd importu wiersza %s z Excela: %s', row_num, e, exc_info=True)
            errors.append({'row': row_num, 'reason': f'Nieoczekiwany błąd: {e}'})

    return {'created': created, 'updated': updated, 'errors': errors}


@login_required
def user_chip(request, pk):
    if not request.user.is_staff:
        messages.error(request, 'Brak uprawnień do panelu użytkowników - dostępny tylko dla roli Admin.')
        return redirect('dashboard')
    user = get_object_or_404(User, pk=pk)
    profile, _ = UserProfile.objects.get_or_create(user=user)
    form = UserChipForm(user=user)

    if request.method == 'POST':
        form = UserChipForm(request.POST, user=user)
        if form.is_valid():
            chip_number = form.cleaned_data['chip_number']
            profile.chip_number = chip_number
            profile.save()
            messages.success(request, f'Numer chip dla {user.get_full_name()} został zmieniony.')
            return redirect('user_list')

    return render(request, 'productions/user_chip.html', {
        'form': form, 'edit_user': user,
    })


# ══════════════════════════════════════════════
# Zarządzanie stałą pulą adresów email (pierwsza produkcja)
# ══════════════════════════════════════════════

@login_required
def notification_email_list(request):
    if not request.user.is_staff:
        messages.error(request, 'Brak uprawnień do panelu Zarządzanie - dostępny tylko dla roli Admin.')
        return redirect('dashboard')
    form = NotificationRecipientForm()
    if request.method == 'POST':
        form = NotificationRecipientForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Adres email został dodany do stałej puli.')
            return redirect('notification_email_list')

    acs_configured = bool(settings.ACS_EMAIL_CONNECTION_STRING and settings.ACS_EMAIL_SENDER_ADDRESS)

    return render(request, 'productions/notification_email_list.html', {
        'form': form,
        'recipients': NotificationRecipient.objects.all(),
        'acs_configured': acs_configured,
        'bulk_emails_enabled': _bulk_emails_enabled(),
        'recent_logs': EmailLog.objects.select_related('production').all()[:15],
    })


@login_required
@require_POST
def notification_email_delete(request, pk):
    if not request.user.is_staff:
        messages.error(request, 'Brak uprawnień do panelu Zarządzanie - dostępny tylko dla roli Admin.')
        return redirect('dashboard')
    recipient = get_object_or_404(NotificationRecipient, pk=pk)
    recipient.delete()
    messages.success(request, f'Adres {recipient.email} został usunięty ze stałej puli.')
    return redirect('notification_email_list')


@login_required
@require_POST
def notification_email_toggle(request):
    """Włącza/wyłącza globalną wysyłkę maili do grupy mailowej - do
    bezpiecznego testowania aplikacji bez zalewania prawdziwych adresów
    mailami. Nie dotyczy przycisku "Wyślij testowy mail"."""
    if not request.user.is_staff:
        messages.error(request, 'Brak uprawnień do panelu Zarządzanie - dostępny tylko dla roli Admin.')
        return redirect('dashboard')
    email_settings = EmailSettings.get_solo()
    email_settings.bulk_emails_enabled = not email_settings.bulk_emails_enabled
    email_settings.save(update_fields=['bulk_emails_enabled'])
    if email_settings.bulk_emails_enabled:
        messages.success(request, 'Wysyłka maili do grupy mailowej została włączona.')
    else:
        messages.warning(request, 'Wysyłka maili do grupy mailowej została wyłączona (tryb testowy).')
    return redirect('notification_email_list')


@login_required
@require_POST
def notification_email_test(request):
    """Wysyłka testowego maila – do zweryfikowania konfiguracji wysyłki
    (Azure Communication Services albo plik lokalny w trybie dev)."""
    if not request.user.is_staff:
        messages.error(request, 'Brak uprawnień do panelu Zarządzanie - dostępny tylko dla roli Admin.')
        return redirect('dashboard')
    test_email = request.POST.get('test_email', '').strip()
    if test_email:
        recipients = [test_email]
    else:
        recipients = sorted(_notification_pool_emails())

    if not recipients:
        messages.error(
            request,
            'Brak adresu do testu – wpisz adres testowy albo dodaj przynajmniej '
            'jeden aktywny adres do stałej puli.',
        )
        return redirect('notification_email_list')

    acs_configured = bool(settings.ACS_EMAIL_CONNECTION_STRING and settings.ACS_EMAIL_SENDER_ADDRESS)
    subject = '[FirstTrack] Testowy mail'
    body = '\n'.join([
        'To jest testowy mail z systemu FirstTrack.',
        '',
        f'Backend wysyłki: {"Azure Communication Services" if acs_configured else "plik lokalny (tryb dev, brak danych ACS)"}',
        '',
        'Jeśli ten mail dotarł na skrzynkę – wysyłka działa poprawnie.',
        '',
        '-- FirstTrack, H. & J. Brüggen KG --',
    ])

    success = True
    error_msg = ''
    try:
        send_mail(subject=subject, message=body, from_email=settings.DEFAULT_FROM_EMAIL,
                  recipient_list=recipients, fail_silently=False)
    except Exception as e:
        success = False
        error_msg = str(e)
        logger.error('Błąd wysyłki testowego maila: %s', e)

    EmailLog.objects.create(
        production=None, recipient=', '.join(recipients),
        subject=subject, body=body, success=success, error_msg=error_msg,
    )

    if success:
        messages.success(request, f'Testowy mail wysłany do: {", ".join(recipients)}')
    else:
        messages.error(request, f'Błąd wysyłki testowego maila: {error_msg}')
    return redirect('notification_email_list')
