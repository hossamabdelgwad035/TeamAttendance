"""XLSX round trips and mocked HTTP only; the inherited guard forbids DB access."""
from datetime import date, datetime, time, timedelta
from io import BytesIO
from types import SimpleNamespace as NS
from zipfile import ZipFile

import pytest
from flask_babel import force_locale, gettext
from openpyxl import load_workbook

from test_attendance import system
from test_attendance_dashboard import inputs, person, attendance, leave, DAY, UTC, browser
from app.attendance import dashboard, rules, store
from app.attendance.export import attendance_workbook


@pytest.fixture
def projection(system, monkeypatch):
    data = inputs()
    data['participants'] = [person() for _ in range(5)]
    attendance(data, delay=21)
    data['records'].append(NS(user_id=data['participants'][2].id, work_date=DAY,
        check_in_at=None, check_out_at=None, status='confirmed_absent', review_status='resolved', checkout_source=None))
    segment = leave(data); segment.user_id = data['participants'][3].id
    hourly = leave(data, kind='hourly', minutes=90)
    hourly.user_id = data['participants'][4].id
    hourly.leave_review_required = True
    first, _ = rules.period(DAY, 16)
    data['records'].append(NS(user_id=data['participants'][4].id,work_date=DAY,
        check_in_at=first,check_out_at=first+timedelta(hours=18),scheduled_start_at=first,
        status='completed',review_status='pending',checkout_source='system_auto_checkout'))
    now = datetime(2026,11,3,12,tzinfo=UTC)
    monkeypatch.setattr(rules,'now_utc',lambda:now)
    reads = []
    monkeypatch.setattr(store,'dashboard_data',lambda start,end:(reads.append((start,end)),data)[1])
    return NS(system=system,data=data,now=now,reads=reads)


QUERY = '?preset=custom&start=2026-11-02&end=2026-11-02'


@pytest.mark.parametrize('who,status',[(0,403),(1,200),(2,200)])
@pytest.mark.parametrize('locale',['ar','en'])
def test_export_permissions_language_types_and_same_aggregation(projection,who,status,locale):
    client = browser(projection.system,projection.system.users[who])
    client.set_cookie('teamattendance_language',locale)
    response = client.get('/attendance/dashboard/export.xlsx'+QUERY)
    assert response.status_code == status
    if status == 403:
        assert not projection.reads
        return
    assert response.mimetype == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    assert 'attachment' in response.headers['Content-Disposition']
    assert 'attendance_2026-11-02_to_2026-11-02.xlsx' in response.headers['Content-Disposition']
    assert response.headers['Cache-Control'] == 'no-store'
    assert projection.reads == [(DAY,DAY)]
    expected = dashboard.aggregate(DAY,DAY,projection.now,**projection.data)
    book = load_workbook(BytesIO(response.data))
    with projection.system.app.app_context(), force_locale(locale):
        assert book.sheetnames == [gettext('Summary'),gettext('Daily details')]
        summary,details = book.worksheets
        assert [c.value for c in summary[5]] == [gettext(s) for s in
            ('Employee','Days present','Late days','Total late minutes','Missing check-in',
             'Absent (confirmed)','Leave days','Review flags')]
        assert [c.value for c in details[1]] == [gettext(s) for s in
            ('Day','Employee','Status','Check-in','Check-out','Late minutes','Leave note','Review flag / reason')]
        for index,item in enumerate(expected['summaries'],6):
            assert [summary.cell(index,col).value for col in range(2,9)] == [item[k] for k in dashboard.COUNTERS]
        assert [c.value for c in summary[summary.max_row]][1:] == [expected['totals'][k] for k in dashboard.COUNTERS]
        for index,item in enumerate(expected['rows'],2):
            assert details.cell(index,3).value == str(dashboard.STATUS[item['status']][0])
    assert expected['totals'] == dict(present=2,late_count=1,late_minutes=6,missing=1,absent=1,leave=1,review=1)
    assert details['A2'].value.date() == DAY and details['A2'].data_type == 'd'
    assert details['A2'].number_format == 'DD/MM/YYYY'
    times = [cell for row in details.iter_rows(min_row=2,min_col=4,max_col=5) for cell in row if cell.value is not None]
    assert times and all(isinstance(c.value,time) and c.number_format=='HH:MM' for c in times)
    assert time(10,21) in [cell.value for cell in times]
    for index, item in enumerate(expected['rows'], 2):
        late = details.cell(index,6)
        if item['check_in_at']:
            assert late.data_type=='n' and late.value==item['late_minutes']
        else:
            assert late.value is None
        if not item['hourly_minutes'] and not item['partial_minutes']:
            assert details.cell(index,7).value is None
        assert details.cell(index,2).alignment.horizontal == ('right' if locale=='ar' else 'left')
        assert details.cell(index,3).alignment.horizontal == ('right' if locale=='ar' else 'left')
        for column in (1,4,5,6):
            assert details.cell(index,column).alignment.horizontal=='center'
        assert details.cell(index,8).alignment.wrap_text
    assert 'A1:H1' in summary.merged_cells and summary.row_dimensions[1].height>=40
    for sheet, header in ((summary,5),(details,1)):
        assert sheet.print_title_rows==f'${header}:${header}'
        assert sheet.row_dimensions[header].height>=40
        assert all(cell.alignment.horizontal=='center' for cell in sheet[header])
        for row in sheet.iter_rows(min_row=header, max_row=sheet.max_row, min_col=1, max_col=8):
            for cell in row:
                for edge in ('left','right','top','bottom'):
                    side = getattr(cell.border,edge)
                    assert side.style=='thin'
                    assert side.color.type=='rgb' and side.color.rgb[-6:]=='BFBFBF'
    for row in summary.iter_rows(min_row=1,max_row=4,min_col=1,max_col=8):
        for cell in row:
            assert all(getattr(cell.border,edge) is None or getattr(cell.border,edge).style is None
                       for edge in ('left','right','top','bottom'))
    # These empty cells must be bordered just like headers, populated rows and totals.
    assert any(details.cell(row,6).value is None for row in range(2,details.max_row+1))
    assert any(details.cell(row,7).value is None for row in range(2,details.max_row+1))
    assert any(details.cell(row,8).value is None for row in range(2,details.max_row+1))
    assert summary['B2'].alignment.horizontal==summary['B3'].alignment.horizontal=='center'
    assert all(summary.cell(row,column).alignment.horizontal=='center'
               for row in range(6,summary.max_row+1) for column in range(2,9))
    assert all(sheet.sheet_view.rightToLeft is (locale=='ar') for sheet in book)
    assert details.auto_filter.ref == f'A1:H{details.max_row}' and details.freeze_panes
    assert all(sheet.page_setup.orientation=='landscape' and sheet.page_setup.fitToWidth==1 for sheet in book)
    assert summary['B3'].value == projection.now.astimezone(rules.CAIRO).replace(tzinfo=None)
    assert not projection.system.commits
    book.close()


@pytest.mark.parametrize('name',['=HYPERLINK("https://example.invalid","x")','+1+1','-1+1','@SUM(A1:A2)','\t=1+1','\r=1+1'])
def test_hostile_names_and_all_text_are_explicit_strings_without_formulas(projection,name):
    projection.data['participants'][0].display_name = name
    report = dashboard.aggregate(DAY,DAY,projection.now,**projection.data)
    for row in report['rows']:
        row['private_note'] = 'PRIVATE-NOT-FOR-EXPORT'
        row['latitude'] = 'PRIVATE-NOT-FOR-EXPORT'
    with projection.system.app.app_context(),force_locale('en'):
        output = attendance_workbook(report,DAY,DAY,projection.now,name,'en')
    with ZipFile(output) as archive:
        xml = b''.join(archive.read(n) for n in archive.namelist() if n.startswith('xl/worksheets/'))
        assert b'<f>' not in xml and b'PRIVATE-NOT-FOR-EXPORT' not in xml
    output.seek(0)
    book = load_workbook(output)
    # XML parsers may normalize CR to LF; neither representation may become a formula.
    expected = name.replace('\r','\n')
    assert book.worksheets[0]['D3'].value.replace('\r','\n') == expected
    matches = [c for sheet in book for row in sheet for c in row
               if isinstance(c.value,str) and c.value.replace('\r','\n')==expected]
    assert len(matches)>=3
    for sheet in book:
        for row in sheet:
            for cell in row:
                if isinstance(cell.value,str):
                    assert cell.data_type=='s' and cell.quotePrefix
    book.close()


def test_partial_leave_and_auto_checkout_notes_use_projection_only(projection):
    segment = projection.data['segments'][0]
    segment.status = 'partially_cancelled'
    projection.data['cancellations'].append(NS(leave_segment_id=segment.id,
        starts_at=segment.starts_at,ends_at=segment.starts_at+timedelta(hours=2)))
    report = dashboard.aggregate(DAY,DAY,projection.now,**projection.data)
    with projection.system.app.app_context(),force_locale('en'):
        output = attendance_workbook(report,DAY,DAY,projection.now,'Synthetic','en')
    book = load_workbook(output)
    details = book.worksheets[1]
    notes = [details.cell(row,7).value for row in range(2,details.max_row+1)]
    assert 'Leave remaining after cancellation: 240 minutes' in notes
    assert 'Hourly leave: 90 minutes' in notes
    reviews = [details.cell(row,8).value for row in range(2,details.max_row+1)]
    assert 'Needs review: Auto check-out' in reviews
    book.close()


@pytest.mark.parametrize('query',[
    '?preset=custom&start=bad&end=2026-11-02',
    '?preset=custom&start=2026-10-01&end=2026-11-01'])
def test_export_uses_same_range_errors_without_reading_or_generating_file(projection,query):
    client = browser(projection.system,projection.system.users[1])
    client.set_cookie('teamattendance_language','en')
    page=client.get('/attendance/dashboard'+query)
    export=client.get('/attendance/dashboard/export.xlsx'+query)
    assert page.status_code==export.status_code==400
    message = ('Choose a valid start and end date.' if 'bad' in query else
               'Choose a date range of no more than 31 days.')
    assert message in page.text and message in export.text and export.mimetype=='text/html'
    assert 'Content-Disposition' not in export.headers and not projection.reads


@pytest.mark.parametrize('preset,today,start,end',[
    ('last_week',date(2026,11,8),date(2026,11,1),date(2026,11,7)),
    ('last_week',date(2026,11,7),date(2026,10,25),date(2026,10,31)),
    ('last_week',date(2027,1,1),date(2026,12,20),date(2026,12,26)),
    ('last_month',date(2027,1,15),date(2026,12,1),date(2026,12,31)),
    ('last_month',date(2028,3,1),date(2028,2,1),date(2028,2,29)),
    ('last_month',date(2027,3,1),date(2027,2,1),date(2027,2,28))])
def test_completed_period_presets(preset,today,start,end):
    assert dashboard.select_range({'preset':preset},today)==(start,end,preset)


def test_export_button_keeps_filters_and_31_days_allowed(projection):
    client=browser(projection.system,projection.system.users[1])
    client.set_cookie('teamattendance_language','en')
    page=client.get('/attendance/dashboard'+QUERY)
    assert 'formaction="/attendance/dashboard/export.xlsx"' in page.text
    assert 'name="preset"' in page.text and 'name="start"' in page.text and 'name="end"' in page.text
    assert 'Last week' in page.text and 'Last month' in page.text and 'Export to Excel' in page.text
    response=client.get('/attendance/dashboard/export.xlsx?preset=custom&start=2026-10-01&end=2026-10-31')
    assert response.status_code==200 and projection.reads[-1]==(date(2026,10,1),date(2026,10,31))
