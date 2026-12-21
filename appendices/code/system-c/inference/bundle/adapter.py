"""Adapter for the existing fitted CU XGBoost pipeline; never fits a model."""
import math
import time


def load_model(artifact, contract):
    import joblib

    pipeline = joblib.load(artifact)
    names = contract["feature_names"]
    if list(getattr(pipeline, "feature_names_in_", [])) != names:
        raise ValueError("fitted pipeline feature order mismatch")
    steps = dict(getattr(pipeline, "named_steps", {}))
    if set(("preprocessor", "model")) - set(steps):
        raise ValueError("fitted preprocessing pipeline is missing")
    estimator = steps["model"]
    if estimator.__class__.__name__ != "XGBRegressor":
        raise ValueError("artifact estimator is not the selected XGBRegressor")
    for key, expected in contract["expected_estimator_params"].items():
        actual = estimator.get_params().get(key)
        if actual != expected:
            raise ValueError(f"fitted estimator parameter mismatch: {key}")

    preprocessor = steps["preprocessor"]
    transforms = {name: transformer for name, transformer, _ in preprocessor.transformers_}
    numeric = transforms.get("numeric")
    categorical = transforms.get("categorical")
    if numeric is None or categorical is None:
        raise ValueError("expected fitted numeric and categorical transforms")
    categorical_names = contract["categorical_features"]
    numeric_names = [name for name in names if name not in categorical_names]
    if list(preprocessor.transformers_[0][2]) != numeric_names:
        raise ValueError("fitted numeric feature order mismatch")
    if numeric.named_steps["imputer"].strategy != "median":
        raise ValueError("unexpected numeric imputation")
    categorical_steps = categorical.named_steps
    if categorical_steps["imputer"].strategy != "most_frequent":
        raise ValueError("unexpected categorical imputation")
    encoder = categorical_steps["encoder"]
    if encoder.__class__.__name__ != "OneHotEncoder" or encoder.handle_unknown != "ignore":
        raise ValueError("unexpected fitted categorical encoder")
    import numpy as np
    if encoder.dtype != np.float32:
        raise ValueError("unexpected fitted one-hot output dtype")
    if list(preprocessor.transformers_[1][2]) != categorical_names:
        raise ValueError("fitted categorical feature order mismatch")
    contract["_categorical_vocabulary"] = {
        name: [str(value) for value in categories]
        for name, categories in zip(categorical_names, encoder.categories_)
    }
    return pipeline


def build_features(context, contract):
    from feature_mapping import build_features as map_features

    return map_features(context, contract)


def _single_finite_nonnegative(value):
    if isinstance(value, (str, bytes, bool)):
        raise ValueError("model must return one finite prediction")
    try:
        values = [float(value)] if isinstance(value, (int, float)) else [float(item) for item in value]
    except (TypeError, ValueError):
        raise ValueError("model must return one finite prediction") from None
    if len(values) != 1 or not math.isfinite(values[0]):
        raise ValueError("model must return one finite prediction")
    # The finalized evaluation code applies np.maximum(prediction, 0.0).
    return max(0.0, values[0])


def predict_ms(model, ordered_features, contract):
    import pandas as pd

    names = contract["feature_names"]
    if list(ordered_features) != names:
        raise ValueError("ordered feature input mismatch")
    frame = pd.DataFrame([[ordered_features[name] for name in names],], columns=names)
    prediction = model.predict(frame)
    return _single_finite_nonnegative(prediction)


def validate_ordered_features(ordered_features, contract):
    """Validate one already mapped feature row without changing its values/order."""
    names = contract["feature_names"]
    if not isinstance(ordered_features, dict) or list(ordered_features) != names:
        raise ValueError("ordered feature input mismatch")
    categorical = set(contract.get("categorical_features", ()))
    for name, value in ordered_features.items():
        if value is None:
            continue
        if name in categorical:
            if not isinstance(value, str) or not value:
                raise ValueError(f"invalid categorical feature value: {name}")
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"invalid numeric feature value: {name}")
        elif not math.isfinite(float(value)):
            raise ValueError(f"non-finite feature value: {name}")
    return ordered_features


def _dataframe(ordered_features, contract):
    import pandas as pd

    names = contract["feature_names"]
    if not isinstance(ordered_features, dict) or list(ordered_features) != names:
        raise ValueError("ordered feature input mismatch")
    return pd.DataFrame([[ordered_features[name] for name in names]], columns=names)


class UnsupportedSingleRowPreprocessor(ValueError):
    """The fitted transformer layout is outside the candidate's safe subset."""


def _scalar(value):
    return value.item() if hasattr(value, "item") else value


def _audit_missing_sentinel(value):
    value = _scalar(value)
    try:
        if math.isnan(float(value)):
            return "NaN"
    except (TypeError, ValueError):
        pass
    return value


def _is_missing(value, sentinel):
    if sentinel is None:
        return value is None
    try:
        if math.isnan(float(sentinel)):
            # sklearn's object-column mask for missing_values=np.nan uses NaN
            # identity/equality semantics. Python None is distinct: with
            # OneHotEncoder(handle_unknown="ignore") it remains an unknown
            # category instead of receiving the imputer statistic.
            return bool(value != value)
    except (TypeError, ValueError):
        pass
    try:
        equal = value == sentinel
        return bool(equal)
    except (TypeError, ValueError):
        return False


def _is_numeric_missing(value, sentinel):
    """Numeric DataFrame columns coerce Python None to the NaN sentinel."""
    if value is None:
        try:
            if math.isnan(float(sentinel)):
                return True
        except (TypeError, ValueError):
            pass
    return _is_missing(value, sentinel)


def _numeric_input_value(feature, value, statistic, missing_sentinel):
    if _is_numeric_missing(value, missing_sentinel):
        value = statistic
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"numeric conversion failed feature={feature!r} value={value!r} "
            f"value_type={type(value).__name__} operation=float(value)") from exc


class SingleRowPreprocessor:
    """Direct single-row equivalent derived from a fitted ColumnTransformer.

    Only fitted imputer statistics, encoder categories/options, transformer
    order, dtype, and sparse-output mode are read. Unsupported fitted layouts
    raise and let the caller retain the reference Pipeline.predict path.
    """
    def __init__(self, model, contract):
        import numpy as np
        from scipy import sparse

        self.np = np
        self.sparse = sparse
        self.contract = contract
        self.preprocessor = model.named_steps["preprocessor"]
        if not hasattr(self.preprocessor, "transformers_"):
            raise UnsupportedSingleRowPreprocessor("preprocessor is not a fitted ColumnTransformer")
        weights = getattr(self.preprocessor, "transformer_weights", None)
        if weights:
            raise UnsupportedSingleRowPreprocessor("weighted ColumnTransformer branches are unsupported")
        self.categorical_names = set(contract.get("categorical_features", ()))
        self.feature_names = list(contract["feature_names"])
        self.branches = []
        seen = []
        for name, transformer, raw_columns in self.preprocessor.transformers_:
            if isinstance(raw_columns, str):
                columns = [raw_columns]
            elif isinstance(raw_columns, (list, tuple, np.ndarray)):
                columns = list(raw_columns)
            else:
                raise UnsupportedSingleRowPreprocessor(f"unsupported column selector in {name}")
            if transformer == "drop":
                if columns:
                    raise UnsupportedSingleRowPreprocessor(f"dropped fitted columns in {name}")
                continue
            if transformer == "passthrough" or not columns:
                raise UnsupportedSingleRowPreprocessor(f"passthrough or empty fitted branch in {name}")
            if not all(isinstance(column, str) for column in columns):
                raise UnsupportedSingleRowPreprocessor(f"non-name columns in {name}")
            categorical_flags = [column in self.categorical_names for column in columns]
            if all(categorical_flags):
                kind = "categorical"
            elif not any(categorical_flags):
                kind = "numeric"
            else:
                raise UnsupportedSingleRowPreprocessor(f"mixed categorical and numeric branch in {name}")
            steps = list(getattr(transformer, "steps", [(name, transformer)]))
            components = [component for _, component in steps]
            if kind == "numeric":
                if len(components) != 1 or components[0].__class__.__name__ != "SimpleImputer":
                    raise UnsupportedSingleRowPreprocessor(f"unsupported numeric fitted steps in {name}")
                imputer = components[0]
                self._check_imputer(imputer, columns, name)
                stats = np.asarray(imputer.statistics_)
                if not np.issubdtype(stats.dtype, np.number):
                    raise UnsupportedSingleRowPreprocessor(f"non-numeric statistics in {name}")
                if any(_is_missing(value, np.nan) for value in stats.tolist()):
                    raise UnsupportedSingleRowPreprocessor(f"empty numeric statistic in {name}")
                branch = {"name":name, "kind":kind, "columns":columns,
                          "imputer":imputer, "statistics":stats}
                branch["width"] = len(columns)
                branch["dtype"] = stats.dtype
            else:
                if (len(components) != 2
                        or components[0].__class__.__name__ != "SimpleImputer"
                        or components[1].__class__.__name__ != "OneHotEncoder"):
                    raise UnsupportedSingleRowPreprocessor(f"unsupported categorical fitted steps in {name}")
                imputer, encoder = components
                self._check_imputer(imputer, columns, name)
                if encoder.handle_unknown != "ignore":
                    raise UnsupportedSingleRowPreprocessor("encoder does not ignore unknown categories")
                if getattr(encoder, "drop_idx_", None) is not None:
                    raise UnsupportedSingleRowPreprocessor("dropped one-hot categories are unsupported")
                if getattr(encoder, "_infrequent_enabled", False):
                    raise UnsupportedSingleRowPreprocessor("infrequent-category grouping is unsupported")
                if len(encoder.categories_) != len(columns):
                    raise UnsupportedSingleRowPreprocessor(f"encoder category count mismatch in {name}")
                if any(_is_missing(value, imputer.missing_values)
                       for value in imputer.statistics_):
                    raise UnsupportedSingleRowPreprocessor(f"empty categorical statistic in {name}")
                category_maps = []
                for categories in encoder.categories_:
                    try:
                        category_maps.append({_scalar(value):index
                                              for index,value in enumerate(categories)})
                    except TypeError:
                        raise UnsupportedSingleRowPreprocessor("unhashable encoder categories") from None
                branch = {"name":name, "kind":kind, "columns":columns,
                          "imputer":imputer, "encoder":encoder,
                          "category_maps":category_maps,
                          "categories":encoder.categories_}
                branch["width"] = sum(len(categories) for categories in encoder.categories_)
                branch["dtype"] = np.dtype(encoder.dtype)
            self.branches.append(branch)
            seen.extend(columns)
        if len(seen) != len(set(seen)) or set(seen) != set(self.feature_names):
            raise UnsupportedSingleRowPreprocessor("fitted branches do not cover the contract exactly once")
        if not hasattr(self.preprocessor, "sparse_output_"):
            raise UnsupportedSingleRowPreprocessor("fitted sparse-output mode is unavailable")
        self.sparse_output = bool(self.preprocessor.sparse_output_)
        self.output_width = sum(branch["width"] for branch in self.branches)
        self.output_dtype = np.result_type(*(branch["dtype"] for branch in self.branches))
        try:
            self.transformed_feature_names = list(self.preprocessor.get_feature_names_out())
        except Exception as exc:
            raise UnsupportedSingleRowPreprocessor("fitted transformed feature order is unavailable") from exc
        if len(self.transformed_feature_names) != self.output_width:
            raise UnsupportedSingleRowPreprocessor("fitted transformed feature width mismatch")
        estimator_width = getattr(model.named_steps["model"], "n_features_in_", self.output_width)
        if estimator_width != self.output_width:
            raise UnsupportedSingleRowPreprocessor("fitted estimator input width mismatch")

    @staticmethod
    def _check_imputer(imputer, columns, branch_name):
        if getattr(imputer, "add_indicator", False):
            raise UnsupportedSingleRowPreprocessor(f"missing indicators are unsupported in {branch_name}")
        if len(getattr(imputer, "statistics_", ())) != len(columns):
            raise UnsupportedSingleRowPreprocessor(f"imputer statistics mismatch in {branch_name}")

    def audit(self):
        branches = []
        for branch in self.branches:
            item = {"name":branch["name"], "kind":branch["kind"],
                    "input_features":list(branch["columns"]),
                    "imputer_class":branch["imputer"].__class__.__name__,
                    "imputer_strategy":getattr(branch["imputer"], "strategy", None),
                    "imputer_missing_values":_audit_missing_sentinel(branch["imputer"].missing_values),
                    "imputer_statistics":[_scalar(value) for value in branch["imputer"].statistics_],
                    "output_width":branch["width"], "output_dtype":str(branch["dtype"])}
            if branch["kind"] == "categorical":
                encoder = branch["encoder"]
                item.update({"encoder_class":encoder.__class__.__name__,
                             "handle_unknown":encoder.handle_unknown,
                             "encoder_dtype":str(encoder.dtype),
                             "categories":[[_scalar(value) for value in values]
                                           for values in branch["categories"]]})
            branches.append(item)
        return {"input_feature_order":self.feature_names,
                "transformer_order":[branch["name"] for branch in self.branches],
                "branches":branches,
                "transformed_feature_order":self.transformed_feature_names,
                "output_width":self.output_width,
                "output_dtype":str(self.output_dtype),
                "sparse_output":self.sparse_output}

    def transform(self, ordered_features):
        np = self.np
        chunks = []
        for branch in self.branches:
            values = [ordered_features[column] for column in branch["columns"]]
            imputer = branch["imputer"]
            if branch["kind"] == "numeric":
                filled = []
                for column, value, statistic in zip(
                        branch["columns"], values, branch["statistics"]):
                    filled.append(_numeric_input_value(
                        column, value, statistic, imputer.missing_values))
                chunk = np.asarray([filled], dtype=branch["dtype"])
            else:
                encoder = branch["encoder"]
                categories = branch["categories"]
                offset = 0
                row_indices, column_indices = [], []
                dense = None if self.sparse_output else np.zeros(
                    (1, branch["width"]), dtype=branch["dtype"])
                for index, value in enumerate(values):
                    if _is_missing(value, imputer.missing_values):
                        value = imputer.statistics_[index]
                    category_index = branch["category_maps"][index].get(_scalar(value))
                    if category_index is not None:
                        column = offset + category_index
                        if dense is not None:
                            dense[0, column] = 1
                        row_indices.append(0)
                        column_indices.append(column)
                    offset += len(categories[index])
                if self.sparse_output:
                    data = np.ones(len(column_indices), dtype=branch["dtype"])
                    chunk = self.sparse.csr_matrix((data, (row_indices, column_indices)),
                                                   shape=(1, branch["width"]))
                else:
                    chunk = dense
            if self.sparse_output:
                if not self.sparse.issparse(chunk):
                    chunk = self.sparse.csr_matrix(chunk)
            elif self.sparse.issparse(chunk):
                chunk = chunk.toarray()
            chunks.append(chunk)
        if self.sparse_output:
            result = self.sparse.hstack(chunks, format="csr").tocsr()
            result.sort_indices()
        else:
            result = np.hstack(chunks)
        if result.shape != (1, self.output_width):
            raise ValueError("single-row transformed matrix has unexpected shape")
        return result


def build_single_row_preprocessor(model, contract):
    return SingleRowPreprocessor(model, contract)


def _matrix_equal(reference, candidate):
    import numpy as np
    from scipy import sparse

    if reference.shape != candidate.shape or reference.dtype != candidate.dtype:
        return False, None, {"reason":"shape_or_dtype_mismatch", "nan_mask_mismatch_count":0,
                            "reference_nan_count":0, "candidate_nan_count":0, "infinity_count":0}
    if sparse.issparse(reference) != sparse.issparse(candidate):
        return False, None, {"reason":"sparse_dense_representation_mismatch",
                            "nan_mask_mismatch_count":0, "reference_nan_count":0,
                            "candidate_nan_count":0, "infinity_count":0}
    if sparse.issparse(reference) and reference.format != candidate.format:
        return False, None, {"reason":"sparse_format_mismatch", "nan_mask_mismatch_count":0,
                            "reference_nan_count":0, "candidate_nan_count":0, "infinity_count":0}
    # Dense views are small (one request row) and let us compare NaN masks
    # explicitly while still requiring identical sparse/dense representation.
    left = reference.toarray() if sparse.issparse(reference) else np.asarray(reference)
    right = candidate.toarray() if sparse.issparse(candidate) else np.asarray(candidate)
    if not np.issubdtype(left.dtype, np.number) or not np.issubdtype(right.dtype, np.number):
        return False, None, {"reason":"non_numeric_transformed_output", "nan_mask_mismatch_count":0,
                            "reference_nan_count":0, "candidate_nan_count":0, "infinity_count":0}
    left_nan, right_nan = np.isnan(left), np.isnan(right)
    nan_mismatches = int(np.count_nonzero(left_nan != right_nan))
    left_inf, right_inf = np.isinf(left), np.isinf(right)
    infinity_count = int(np.count_nonzero(left_inf) + np.count_nonzero(right_inf))
    finite_mask = np.isfinite(left) & np.isfinite(right)
    if finite_mask.any():
        differences = np.abs(left[finite_mask] - right[finite_mask])
        if not np.isfinite(differences).all():
            return False, None, {"reason":"non_finite_transformed_difference",
                                "nan_mask_mismatch_count":nan_mismatches,
                                "reference_nan_count":int(np.count_nonzero(left_nan)),
                                "candidate_nan_count":int(np.count_nonzero(right_nan)),
                                "infinity_count":infinity_count}
        maximum = float(np.max(differences))
        finite_equal = bool(np.array_equal(left[finite_mask], right[finite_mask]))
    else:
        maximum, finite_equal = 0.0, True
    missing_equal = nan_mismatches == 0
    no_infinities = infinity_count == 0
    equal = missing_equal and no_infinities and finite_equal
    return equal, maximum, {"nan_mask_mismatch_count":nan_mismatches,
                            "reference_nan_count":int(np.count_nonzero(left_nan)),
                            "candidate_nan_count":int(np.count_nonzero(right_nan)),
                            "infinity_count":infinity_count}


def _display_matrix_value(value):
    value = _scalar(value)
    try:
        numeric = float(value)
        if math.isnan(numeric):
            return "NaN"
        if math.isinf(numeric):
            return "Infinity" if numeric > 0 else "-Infinity"
    except (TypeError, ValueError):
        pass
    return value


def _matrix_mismatches(reference, candidate, feature_names, fixture, row, contract,
                       *, max_columns=8):
    """Describe exact mismatched transformed cells for one single-row fixture."""
    import numpy as np
    from scipy import sparse

    left = reference.toarray() if sparse.issparse(reference) else np.asarray(reference)
    right = candidate.toarray() if sparse.issparse(candidate) else np.asarray(candidate)
    if left.shape != right.shape:
        return {"fixture":fixture, "reason":"shape_mismatch",
                "reference_shape":list(left.shape), "candidate_shape":list(right.shape),
                "mismatching_columns":[], "mismatching_column_count":None}
    if left.ndim != 2 or left.shape[0] != 1:
        return {"fixture":fixture, "reason":"unexpected_row_shape",
                "reference_shape":list(left.shape), "candidate_shape":list(right.shape),
                "mismatching_columns":[], "mismatching_column_count":None}
    mismatches = []
    for column in range(left.shape[1]):
        a, b = left[0, column], right[0, column]
        a_nan, b_nan = bool(np.isnan(a)), bool(np.isnan(b))
        a_inf, b_inf = bool(np.isinf(a)), bool(np.isinf(b))
        if a_nan != b_nan:
            differs = True
        elif a_nan:
            differs = False
        elif a_inf or b_inf:
            differs = True
        else:
            differs = bool(a != b)
        if differs:
            a_value, b_value = _display_matrix_value(a), _display_matrix_value(b)
            delta = None
            if not isinstance(a_value, str) and not isinstance(b_value, str):
                delta = float(a)-float(b)
                if not math.isfinite(delta):
                    delta = "non_finite_difference"
            name = feature_names[column] if column < len(feature_names) else f"column_{column}"
            raw_feature = name.split("__", 1)[-1]
            categorical_name = next((feature for feature in contract.get("categorical_features", ())
                                     if raw_feature.startswith(feature + "_")), None)
            if categorical_name:
                if categorical_name in fixture["missing_features"]:
                    origin = "categorical_imputation"
                elif categorical_name in fixture["unknown_categories"]:
                    origin = "unknown_category_handling"
                else:
                    origin = "one_hot_encoding_or_category_offset"
            elif raw_feature in fixture["missing_features"]:
                origin = "numerical_imputation"
            else:
                origin = "numeric_value_or_transformed_feature_order"
            mismatches.append({"index":column, "feature_name":name,
                               "expected":a_value, "actual":b_value, "difference":delta,
                               "likely_origin":origin})
    return {"fixture":fixture, "mismatching_columns":mismatches[:max_columns],
            "mismatching_column_count":len(mismatches),
            "all_mismatching_column_indices":[item["index"] for item in mismatches],
            "additional_columns_omitted":max(0, len(mismatches)-max_columns)}


def _fixture_identity(row, index, contract):
    missing, unknown = [], []
    categorical = set(contract.get("categorical_features", ()))
    vocab = contract.get("_categorical_vocabulary", {})
    for name, value in row.items():
        try:
            actual_nan = bool(value != value)
        except (TypeError, ValueError):
            actual_nan = False
        if value is None or actual_nan:
            missing.append(name)
        elif name in categorical and value not in vocab.get(name, ()):
            unknown.append(name)
    return {"id":f"row-{index:03d}", "row_index":index,
            "endpoint_id":row.get("endpoint_id"), "http_method":row.get("http_method"),
            "missing_features":missing, "unknown_categories":unknown}


def verify_single_row_preprocessor(model, optimizer, rows, contract,
                                   abs_tolerance=1e-9, rel_tolerance=1e-7,
                                   max_mismatch_examples=12):
    """Compare transformed representation and final prediction to fitted pipeline."""
    max_matrix_difference = 0.0
    max_prediction_difference = 0.0
    matrix_exact = True
    prediction_parity = True
    matrix_nan_mask_mismatch_count = 0
    transformed_infinity_count = 0
    mismatching_rows = 0
    mismatching_cells = 0
    mismatching_columns = set()
    mismatch_examples = []
    structure_mismatch_counts = {}
    for row_index, row in enumerate(rows):
        validate_ordered_features(row, contract)
        reference_frame = _dataframe(row, contract)
        reference_matrix = model.named_steps["preprocessor"].transform(reference_frame)
        try:
            candidate_matrix = optimizer.transform(row)
        except Exception as exc:
            fixture = _fixture_identity(row, row_index, contract)
            raise ValueError(
                f"single-row transform failed fixture={fixture!r}; cause={type(exc).__name__}: {exc}") from exc
        equal, matrix_difference, matrix_details = _matrix_equal(reference_matrix, candidate_matrix)
        matrix_exact = matrix_exact and equal
        matrix_nan_mask_mismatch_count += matrix_details["nan_mask_mismatch_count"]
        transformed_infinity_count += matrix_details["infinity_count"]
        if matrix_difference is not None:
            max_matrix_difference = max(max_matrix_difference, matrix_difference)
        if not equal:
            reason = matrix_details.get("reason")
            if reason:
                structure_mismatch_counts[reason] = structure_mismatch_counts.get(reason, 0) + 1
            mismatch = _matrix_mismatches(
                reference_matrix, candidate_matrix, optimizer.transformed_feature_names,
                _fixture_identity(row, row_index, contract), row, contract)
            if not mismatch.get("mismatching_column_count") and matrix_details.get("reason"):
                mismatch["matrix_comparison_reason"] = matrix_details["reason"]
            if not mismatch.get("mismatching_column_count") and matrix_details.get("reason"):
                mismatch["reference_dtype"] = str(getattr(reference_matrix, "dtype", "unknown"))
                mismatch["candidate_dtype"] = str(getattr(candidate_matrix, "dtype", "unknown"))
                mismatch["reference_representation"] = (
                    f"sparse:{reference_matrix.format}" if hasattr(reference_matrix, "format") else "dense")
                mismatch["candidate_representation"] = (
                    f"sparse:{candidate_matrix.format}" if hasattr(candidate_matrix, "format") else "dense")
                mismatch["reference_shape"] = list(reference_matrix.shape)
                mismatch["candidate_shape"] = list(candidate_matrix.shape)
            mismatching_rows += 1
            if mismatch.get("mismatching_column_count") is not None:
                mismatching_cells += mismatch["mismatching_column_count"]
                mismatching_columns.update(mismatch.get("all_mismatching_column_indices", ()))
            if len(mismatch_examples) < max_mismatch_examples:
                mismatch_examples.append(mismatch)
        reference_prediction = _single_finite_nonnegative(model.predict(reference_frame))
        candidate_prediction = _single_finite_nonnegative(
            model.named_steps["model"].predict(candidate_matrix))
        difference = abs(reference_prediction-candidate_prediction)
        if not math.isfinite(difference):
            raise ValueError(f"non-finite prediction difference at row {row_index}")
        max_prediction_difference = max(max_prediction_difference, difference)
        if difference > max(abs_tolerance, abs(reference_prediction)*rel_tolerance):
            prediction_parity = False
    return {"passed":matrix_exact and prediction_parity,
            "transformed_matrix_exact":matrix_exact,
            "max_abs_matrix_difference":max_matrix_difference,
            "nan_mask_mismatch_count":matrix_nan_mask_mismatch_count,
            "transformed_infinity_count":transformed_infinity_count,
            "mismatching_row_count":mismatching_rows,
            "mismatching_column_count":len(mismatching_columns),
            "mismatching_cell_count":mismatching_cells,
            "mismatching_column_indices":sorted(mismatching_columns),
            "mismatching_transformed_features":[
                {"index":index, "feature_name":optimizer.transformed_feature_names[index]}
                for index in sorted(mismatching_columns)],
            "matrix_structure_mismatch_counts":structure_mismatch_counts,
            "mismatch_examples":mismatch_examples,
            "mismatch_examples_limit":max_mismatch_examples,
            "prediction_parity":prediction_parity,
            "max_abs_prediction_difference":max_prediction_difference,
            "prediction_tolerance":f"max({abs_tolerance}, abs(reference) * {rel_tolerance})",
            "rows":len(rows)}


def predict_single_row_profiled(model, optimizer, ordered_features, contract, *, validate=True):
    total_start = time.perf_counter_ns()
    validation_ms = None
    if validate:
        validation_start = time.perf_counter_ns()
        validate_ordered_features(ordered_features, contract)
        validation_ms = (time.perf_counter_ns()-validation_start)/1e6
    preprocessing_start = time.perf_counter_ns()
    transformed = optimizer.transform(ordered_features)
    preprocessing_ms = (time.perf_counter_ns()-preprocessing_start)/1e6
    estimator_start = time.perf_counter_ns()
    result = model.named_steps["model"].predict(transformed)
    estimator_ms = (time.perf_counter_ns()-estimator_start)/1e6
    output_start = time.perf_counter_ns()
    value = _single_finite_nonnegative(result)
    output_ms = (time.perf_counter_ns()-output_start)/1e6
    timings = {"preprocessing_ms":preprocessing_ms,
               "estimator_prediction_ms":estimator_ms,
               "output_validation_ms":output_ms,
               "inference_ms":(time.perf_counter_ns()-total_start)/1e6,
               "dataframe_construction_avoided":True}
    if validation_ms is not None:
        timings["feature_validation_ms"] = validation_ms
    return value, timings


def _install_timing_wrapper(instance, method_name, samples):
    """Temporarily time an existing fitted component method, then restore it."""
    namespace = getattr(instance, "__dict__", None)
    if namespace is None:
        raise TypeError("fitted component does not support temporary timing wrapper")
    had_override = method_name in namespace
    previous_override = namespace.get(method_name)
    original = getattr(instance, method_name)

    def timed(*args, **kwargs):
        started = time.perf_counter_ns()
        try:
            return original(*args, **kwargs)
        finally:
            samples.append((time.perf_counter_ns()-started)/1e6)

    setattr(instance, method_name, timed)

    def restore():
        if had_override:
            setattr(instance, method_name, previous_override)
        else:
            delattr(instance, method_name)

    return restore


def predict_pipeline_profiled(model, ordered_features, contract, *, validate=True):
    """Time the reference fitted Pipeline.predict route without splitting it."""
    total_start = time.perf_counter_ns()
    validation_ms = None
    if validate:
        validation_start = time.perf_counter_ns()
        validate_ordered_features(ordered_features, contract)
        validation_ms = (time.perf_counter_ns() - validation_start) / 1e6
    frame_start = time.perf_counter_ns()
    frame = _dataframe(ordered_features, contract)
    dataframe_ms = (time.perf_counter_ns() - frame_start) / 1e6
    steps = getattr(model, "named_steps", {})
    transform_samples, estimator_samples = [], []
    restores = []
    instrumented = False
    try:
        restores.append(_install_timing_wrapper(
            steps["preprocessor"], "transform", transform_samples))
        restores.append(_install_timing_wrapper(
            steps["model"], "predict", estimator_samples))
        instrumented = True
    except Exception:
        for restore in reversed(restores):
            restore()
        restores = []
    predict_start = time.perf_counter_ns()
    try:
        result = model.predict(frame)
    finally:
        for restore in reversed(restores):
            restore()
    pipeline_predict_ms = (time.perf_counter_ns() - predict_start) / 1e6
    output_start = time.perf_counter_ns()
    value = _single_finite_nonnegative(result)
    output_ms = (time.perf_counter_ns() - output_start) / 1e6
    timings = {
        "dataframe_build_ms": dataframe_ms,
        "pipeline_predict_ms": pipeline_predict_ms,
        "output_validation_ms": output_ms,
        "inference_ms": (time.perf_counter_ns() - total_start) / 1e6,
    }
    if validation_ms is not None:
        timings["feature_validation_ms"] = validation_ms
    if instrumented and transform_samples and estimator_samples:
        timings["preprocessing_ms"] = sum(transform_samples)
        timings["estimator_prediction_ms"] = sum(estimator_samples)
    return value, timings


def predict_profiled(model, ordered_features, contract):
    """Run candidate split-stage prediction using the same fitted components."""
    total_start = time.perf_counter_ns()
    validation_start = time.perf_counter_ns()
    validate_ordered_features(ordered_features, contract)
    validation_ms = (time.perf_counter_ns() - validation_start) / 1e6
    frame_start = time.perf_counter_ns()
    frame = _dataframe(ordered_features, contract)
    dataframe_ms = (time.perf_counter_ns() - frame_start) / 1e6
    steps = model.named_steps
    transform_start = time.perf_counter_ns()
    transformed = steps["preprocessor"].transform(frame)
    preprocessing_ms = (time.perf_counter_ns() - transform_start) / 1e6
    predict_start = time.perf_counter_ns()
    result = steps["model"].predict(transformed)
    prediction_ms = (time.perf_counter_ns() - predict_start) / 1e6
    output_start = time.perf_counter_ns()
    value = _single_finite_nonnegative(result)
    output_ms = (time.perf_counter_ns() - output_start) / 1e6
    return value, {
        "feature_validation_ms": validation_ms,
        "dataframe_build_ms": dataframe_ms,
        "preprocessing_ms": preprocessing_ms,
        "estimator_prediction_ms": prediction_ms,
        "output_validation_ms": output_ms,
        "inference_ms": (time.perf_counter_ns() - total_start) / 1e6,
    }
