import 'package:flutter/material.dart';

import '../../services/import_coordinator.dart';

/// Where a running JSON import is, and what it has done so far.
@immutable
class ImportProgress {
  const ImportProgress({
    this.stage = ImportStage.categories,
    this.result,
    this.finished = false,
  });

  final ImportStage stage;
  final CashbackImportResult? result;
  final bool finished;
}

const _bankNames = {
  'tbank': 'Т-Банк',
  'yandex': 'Яндекс',
  'alfa': 'Альфа',
  'sber': 'Сбер',
  'ozon': 'Ozon',
  'vtb': 'ВТБ',
};

/// Modal view of a running import: the stage (regular categories, extended
/// partner offers, refresh) and, per category, whether it was added,
/// confirmed, changed or already known. Closable once the import finished.
class ImportProgressDialog extends StatelessWidget {
  const ImportProgressDialog({super.key, required this.progress, this.ownerName});

  final ValueNotifier<ImportProgress> progress;
  final String? ownerName;

  @override
  Widget build(BuildContext context) {
    return ValueListenableBuilder<ImportProgress>(
      valueListenable: progress,
      builder: (context, state, _) => PopScope(
        canPop: state.finished,
        child: AlertDialog(
          key: const ValueKey('import-progress-dialog'),
          title: Text(state.finished
              ? 'Импорт завершён${ownerName == null ? '' : ' · $ownerName'}'
              : 'Импорт${ownerName == null ? '' : ' · $ownerName'}'),
          content: SizedBox(
            width: 460,
            child: SingleChildScrollView(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  _StageRow(
                    title: 'Категории кешбэка',
                    state: _stateOf(ImportStage.categories, state),
                    detail: state.result == null ? null : _categorySummary(state.result!),
                  ),
                  _StageRow(
                    title: 'Расширенные предложения',
                    state: _stateOf(ImportStage.partnerOffers, state),
                    detail: _stateOf(ImportStage.partnerOffers, state) == _StageState.done
                        ? 'новых ${state.result!.createdPartnerOffers}, '
                            'обновлено ${state.result!.updatedPartnerOffers}'
                        : null,
                  ),
                  _StageRow(
                    title: 'Обновление данных',
                    state: _stateOf(ImportStage.refresh, state),
                  ),
                  if (state.finished && state.result != null) ..._details(context, state.result!),
                ],
              ),
            ),
          ),
          actions: [
            if (state.finished)
              FilledButton(
                onPressed: () => Navigator.of(context).pop(),
                child: const Text('Готово'),
              ),
          ],
        ),
      ),
    );
  }

  static _StageState _stateOf(ImportStage stage, ImportProgress state) {
    if (state.finished || stage.index < state.stage.index) return _StageState.done;
    if (stage == state.stage) return _StageState.running;
    return _StageState.pending;
  }

  static String _categorySummary(CashbackImportResult result) {
    if (result.categoryChanges.isEmpty) {
      return 'создано ${result.created}, обновлено ${result.updated}';
    }
    int count(CategoryChangeStatus status) => result.changesWith(status).length;
    return [
      'добавилось ${count(CategoryChangeStatus.added)}',
      'подтвердилось ${count(CategoryChangeStatus.confirmed)}',
      'изменилось ${count(CategoryChangeStatus.changed)}',
      'без изменений ${count(CategoryChangeStatus.unchanged)}',
      if (result.skippedCategories.isNotEmpty) 'пропущено ${result.skippedCategories.length}',
    ].join(', ');
  }

  static List<Widget> _details(BuildContext context, CashbackImportResult result) {
    String names(List<CategoryImportChange> changes) {
      final byBank = <String, List<String>>{};
      for (final change in changes) {
        byBank.putIfAbsent(_bankNames[change.bankId] ?? change.bankId, () => []).add(change.name);
      }
      return [for (final entry in byBank.entries) '${entry.key}: ${entry.value.join(', ')}'].join('\n');
    }

    final sections = <(String, String)>[
      for (final (status, title) in const [
        (CategoryChangeStatus.confirmed, 'Подтвердились'),
        (CategoryChangeStatus.added, 'Добавились'),
        (CategoryChangeStatus.changed, 'Изменились'),
      ])
        if (result.changesWith(status).isNotEmpty) (title, names(result.changesWith(status))),
      if (result.skippedCategories.isNotEmpty)
        ('Пропущены (не удалось прочитать название)', result.skippedCategories.join('\n')),
    ];
    if (sections.isEmpty) return const [];
    final theme = Theme.of(context);
    return [
      const Divider(height: 24),
      for (final (title, body) in sections) ...[
        Text(title, style: theme.textTheme.labelLarge),
        Padding(
          padding: const EdgeInsets.only(top: 2, bottom: 10),
          child: Text(body, style: theme.textTheme.bodySmall),
        ),
      ],
    ];
  }
}

enum _StageState { pending, running, done }

class _StageRow extends StatelessWidget {
  const _StageRow({required this.title, required this.state, this.detail});

  final String title;
  final _StageState state;
  final String? detail;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final leading = switch (state) {
      _StageState.done => const Icon(Icons.check_circle, color: Colors.green, size: 20),
      _StageState.running => const SizedBox.square(
          dimension: 18,
          child: CircularProgressIndicator(strokeWidth: 2),
        ),
      _StageState.pending => Icon(Icons.radio_button_unchecked,
          size: 20, color: theme.colorScheme.outline),
    };
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 6),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          SizedBox(width: 24, child: Center(child: leading)),
          const SizedBox(width: 10),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(title,
                    style: TextStyle(
                      fontWeight: state == _StageState.running ? FontWeight.w700 : FontWeight.w500,
                      color: state == _StageState.pending ? theme.colorScheme.outline : null,
                    )),
                if (detail != null)
                  Text(detail!, style: theme.textTheme.bodySmall),
              ],
            ),
          ),
        ],
      ),
    );
  }
}
