import 'package:cashflow/screens/widgets/import_progress_dialog.dart';
import 'package:cashflow/services/import_coordinator.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('the server reply is read into per-category changes', () {
    final result = CashbackImportResult.fromJson({
      'created': 1,
      'updated': 2,
      'imported_banks': [{}],
      'skipped': [],
      'category_changes': [
        {'bank_id': 'sber', 'name': 'АЗС', 'status': 'confirmed'},
        {'bank_id': 'sber', 'name': 'Аптеки', 'status': 'added'},
        {'bank_id': 'vtb', 'name': 'Кино', 'status': 'unchanged'},
      ],
      'skipped_categories': [
        {'bank_id': 'yandex', 'name': 'Яндекс ТаксиЗа поездки…', 'reason': 'long'},
      ],
    });
    expect(result.changesWith(CategoryChangeStatus.confirmed).single.name, 'АЗС');
    expect(result.changesWith(CategoryChangeStatus.added).single.name, 'Аптеки');
    expect(result.skippedCategories, ['Яндекс ТаксиЗа поездки…']);
  });

  testWidgets('the dialog follows each stage and ends with the summary', (tester) async {
    final progress = ValueNotifier(const ImportProgress());
    addTearDown(progress.dispose);
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(body: ImportProgressDialog(progress: progress, ownerName: 'Анна')),
    ));

    expect(find.text('Импорт · Анна'), findsOneWidget);
    expect(find.byType(CircularProgressIndicator), findsOneWidget);
    expect(find.text('Готово'), findsNothing);

    final categories = CashbackImportResult.fromJson({
      'category_changes': [
        {'bank_id': 'sber', 'name': 'АЗС', 'status': 'confirmed'},
        {'bank_id': 'sber', 'name': 'Аптеки', 'status': 'added'},
        {'bank_id': 'sber', 'name': 'Кино', 'status': 'unchanged'},
      ],
    });
    progress.value = ImportProgress(stage: ImportStage.partnerOffers, result: categories);
    await tester.pump();
    expect(
      find.text('добавилось 1, подтвердилось 1, изменилось 0, без изменений 1'),
      findsOneWidget,
    );

    progress.value = ImportProgress(
      stage: ImportStage.refresh,
      result: categories.withPartnerOffers(created: 3, updated: 40),
      finished: true,
    );
    await tester.pump();
    expect(find.text('Импорт завершён · Анна'), findsOneWidget);
    expect(find.text('новых 3, обновлено 40'), findsOneWidget);
    expect(find.text('Подтвердились'), findsOneWidget);
    expect(find.text('Сбер: АЗС'), findsOneWidget);
    expect(find.text('Добавились'), findsOneWidget);
    expect(find.text('Готово'), findsOneWidget);
    expect(find.byType(CircularProgressIndicator), findsNothing);
  });
}
