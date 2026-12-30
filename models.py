import warnings
import numpy as np
from scipy.optimize import curve_fit, root_scalar
from scipy.optimize import OptimizeWarning

# Power function that seems to best fit CRF to bitrate relationship
def power_function(x,a,b):
    return a * x **b

# Function for linear equation
def linear_function(x,a,b):
    return a * x + b

# Bitrate falls by roughly the same percentage for each step of CRF
def exponential_function(x,a,b):
    return np.exp(a * x + b)

# Function to calculate R^2
def calculate_r_squared(y_observed, y_predicted):
    ss_res = np.sum((y_observed - y_predicted) ** 2)        # Sum of squares of residuals
    ss_tot = np.sum((y_observed - np.mean(y_observed)) ** 2) # Total sum of squares
    # If every observed y is identical, variance is zero and R^2 is undefined.
    # Treat a perfect-fit (ss_res ~ 0) case as R^2 = 1, otherwise R^2 = 0.
    if ss_tot == 0:
        return 1.0 if ss_res == 0 else 0.0
    return 1 - (ss_res / ss_tot)

def _safe_curve_fit(func, x_data, y_data):
    # Silences the 'Covariance of the parameters could not be estimated'
    # OptimizeWarning emitted when n_points <= n_params. We don't use the
    # covariance matrix, so the warning is noise for our use case.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", OptimizeWarning)
        params, _ = curve_fit(func, x_data, y_data)
    return params

def fit_power_function(x_data, y_data):
    # Fit the power function to the data
    params = _safe_curve_fit(power_function, x_data, y_data)
    print(f"Fitted Power Curve: y = {params[0]:.2f} x^{params[1]:.2f}")
    r = calculate_r_squared(y_data, power_function(x_data, *params))
    print(f"r^2: {r}")
    return params[0],params[1],r

def fit_linear_function(x_data, y_data):
    # Fit the linear function to the data
    params = _safe_curve_fit(linear_function, x_data, y_data)
    print(f"Fitted Linear eq : y = {params[0]:.2f} x + {params[1]:.2f}")
    r = calculate_r_squared(y_data, linear_function(x_data, *params))
    print(f"r^2: {r}")
    return params[0],params[1],r

def fit_exponential_function(x_data, y_data):
    # This is a straight line once we take the log of the bitrate
    log_y = np.log(y_data)
    a, b = np.polyfit(x_data, log_y, 1)
    print(f"Fitted Exponential Curve: y = e^({a:.4f} x + {b:.2f})")
    r = calculate_r_squared(log_y, linear_function(x_data, a, b))
    print(f"r^2: {r}")
    return a,b,r

# The functions a Model can fit. Not an Enum, as functions can't be Enum members,
# and saved projects refer to these functions by name.
class ModelType:
    LINEAR = linear_function
    POWER = power_function
    EXPONENTIAL = exponential_function


class Model:
    def __init__(self, type, maxsize=None):
        self.modeltype = type
        self.maxsize = maxsize
        self.crf_data = np.array([])
        self.bitrate_data = np.array([])
        self.params = [0] * 2
        self.r_squared = None

    def __setstate__(self, state):
        # Projects saved before we had the exponential model used a linear one, so
        # refit their data
        self.__dict__.update(state)
        if self.modeltype is ModelType.LINEAR:
            self.modeltype = ModelType.EXPONENTIAL
            self._fit()

    def add_data_point(self, crf, bitrate) -> None:
        print(f"Adding data point crf:{crf}, bitrate:{bitrate}")
        # Trim our older (farther) points to keep estimate very accurate
        if self.maxsize and len(self.crf_data) >= self.maxsize:
            self.crf_data = self.crf_data[1:]
            self.bitrate_data = self.bitrate_data[1:]
            print("trimmed some crf data")
        self.crf_data = np.append(self.crf_data, crf)
        self.bitrate_data = np.append(self.bitrate_data, bitrate)
        self._fit()

    def _fit(self) -> None:
        # re-fit our curve and re-calculate r^2
        # A line through 2 points is always an exact fit, so wait for a 3rd before
        # trusting it. Power is noisier so we wait for >= 4 points before fitting.
        if (self.modeltype is ModelType.LINEAR) and (len(self.crf_data) >= 3):
            print("Enough data to fit linear model")
            try:
                self.params[0], self.params[1], self.r_squared = fit_linear_function(self.crf_data, self.bitrate_data)
            except Exception as e:
                print(f"An error occurred during the linear fit function: {e}")
        elif (self.modeltype is ModelType.EXPONENTIAL) and (len(self.crf_data) >= 3):
            print("Enough data to fit exponential model")
            try:
                self.params[0], self.params[1], self.r_squared = fit_exponential_function(self.crf_data, self.bitrate_data)
            except Exception as e:
                print(f"An error occurred during the exponential fit function: {e}")
        elif (self.modeltype is ModelType.POWER) and (len(self.crf_data) >= 4):
            print("Enough data to fit power model")
            try:
                self.params[0], self.params[1], self.r_squared = fit_power_function(self.crf_data, self.bitrate_data)
            except Exception as e:
                print(f"An error occurred during the power fit function: {e}")
        else:
            print("Not enough data to fit function yet")
            
    def crf_given_bitrate(self, bitrate):
        # Solved directly, as the answer can be outside of the range searched below
        if self.modeltype is ModelType.EXPONENTIAL:
            return float((np.log(bitrate) - self.params[1]) / self.params[0])

        def equation_to_solve(x):
            return self.modeltype(x, self.params[0], self.params[1]) - bitrate

        # Use root_scalar to solve for x; set initial bracket based on known x range
        solution = root_scalar(equation_to_solve, bracket=[0.1, 1000], method='brentq')
        
        if solution.converged:
            return solution.root
        else:
            raise ValueError("Root finding did not converge")
        
    def bitrate_given_crf(self, crf):
        return self.modeltype(crf, self.params[0], self.params[1])